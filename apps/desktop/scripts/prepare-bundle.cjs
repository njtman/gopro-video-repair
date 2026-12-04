// SPDX-License-Identifier: MIT
// See BUILD-LICENSE for scope and copyright.
// Build artifacts only: downloads are hash-pinned and kept outside the checkout.
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const crypto = require('node:crypto');
const cp = require('node:child_process');
const { Readable } = require('node:stream');
const { pipeline } = require('node:stream/promises');

const desktop = path.resolve(__dirname, '..');
const root = path.resolve(desktop, '../..');
const lock = JSON.parse(fs.readFileSync(path.join(desktop, 'runtime-lock.json')));
const hash = value => crypto.createHash('sha256').update(value).digest('hex');
const key = hash(root + JSON.stringify(lock)).slice(0, 12);
const build = path.resolve(process.env.GOPRO_DESKTOP_BUILD || path.join(os.tmpdir(), 'gopro-desktop-' + key));
const bundle = path.join(build, 'bundle');
const configuration = path.join(build, 'tauri-bundle.json');
const digest = file => hash(fs.readFileSync(file));

function run(command, args, options = {}) {
  console.log('+', command, ...args);
  const result = cp.spawnSync(command, args, { stdio: 'inherit', ...options });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(command + ' exited with ' + result.status);
}

function versionAtLeast(actual, minimum) {
  const left = actual.split('.').map(Number);
  const right = minimum.split('.').map(Number);
  for (let i = 0; i < Math.max(left.length, right.length); i++) {
    const a = left[i] || 0;
    const b = right[i] || 0;
    if (a !== b) return a > b;
  }
  return true;
}

async function download(url, destination, checksum) {
  if (fs.existsSync(destination) && digest(destination) === checksum) return;
  console.log('Downloading', url);
  const response = await fetch(url);
  if (!response.ok) throw new Error('Download failed: ' + response.status + ' ' + url);
  await pipeline(Readable.fromWeb(response.body), fs.createWriteStream(destination + '.partial'));
  if (digest(destination + '.partial') !== checksum) throw new Error('Checksum mismatch: ' + url);
  fs.renameSync(destination + '.partial', destination);
}

function relocateFFmpeg(prefix) {
  const libdir = path.join(prefix, 'lib');
  const libraries = fs.readdirSync(libdir).filter(name => name.endsWith('.dylib') && !fs.lstatSync(path.join(libdir, name)).isSymbolicLink());
  const executables = ['ffmpeg', 'ffprobe'].map(name => path.join(prefix, 'bin', name));
  for (const file of [...libraries.map(name => path.join(libdir, name)), ...executables]) {
    const library = path.dirname(file) === libdir;
    if (library) run('/usr/bin/install_name_tool', ['-id', '@loader_path/' + path.basename(file), file]);
    const dependencies = cp.execFileSync('/usr/bin/otool', ['-L', file], { encoding: 'utf8' })
      .split('\n').slice(1).map(line => line.trim().split(' (compatibility version')[0]).filter(Boolean);
    for (const dependency of dependencies) {
      if (dependency.startsWith(prefix + '/lib/')) {
        run('/usr/bin/install_name_tool', ['-change', dependency,
          (library ? '@loader_path/' : '@executable_path/../lib/') + path.basename(dependency), file]);
      } else if (!dependency.startsWith('/usr/lib/') && !dependency.startsWith('/System/Library/') && !dependency.startsWith('@loader_path/')) {
        throw new Error('Unbundled FFmpeg dependency: ' + dependency);
      }
    }
    run('/usr/bin/codesign', ['--force', '--sign', '-', file]);
  }
}

async function prepare() {
  if (process.platform !== 'darwin' || process.arch !== 'arm64') throw new Error('This app currently builds only on Apple Silicon macOS.');
  const buildHost = cp.execFileSync('/usr/bin/sw_vers', ['-productVersion'], { encoding: 'utf8' }).trim();
  if (!versionAtLeast(buildHost, lock.minimum_macos)) {
    throw new Error(`Building this app requires macOS ${lock.minimum_macos} or newer; found ${buildHost}.`);
  }
  const baseConfig = JSON.parse(fs.readFileSync(path.join(desktop, 'src-tauri/tauri.conf.json')));
  if (baseConfig.bundle.macOS.minimumSystemVersion !== lock.minimum_macos) {
    throw new Error('The Tauri minimum system version and desktop runtime lock must match.');
  }
  fs.mkdirSync(build, { recursive: true });
  const marker = path.join(build, '.gopro-build-root');
  if (fs.existsSync(marker) && fs.readFileSync(marker, 'utf8') !== root) throw new Error('Build directory belongs to another checkout.');
  if (!fs.existsSync(marker) && fs.readdirSync(build).length) throw new Error('Choose an empty build directory.');
  fs.writeFileSync(marker, root);
  fs.mkdirSync(bundle, { recursive: true });
  const downloads = path.join(build, 'downloads'); fs.mkdirSync(downloads, { recursive: true });
  const pythonArchive = path.join(downloads, 'python-' + lock.python.version + '.tar.gz');
  await download(lock.python.url, pythonArchive, lock.python.sha256);
  if (!fs.existsSync(path.join(bundle, 'python/bin/python3'))) run('/usr/bin/tar', ['-xzf', pythonArchive, '-C', bundle]);

  // Sentry is pure Python. Install only the three pinned, hash-verified wheels
  // needed by the recovery worker into the embedded interpreter.
  const python = path.join(bundle, 'python/bin/python3');
  const sitePackages = path.join(bundle, 'python/lib', 'python' + lock.python.version.split('.').slice(0, 2).join('.') , 'site-packages');
  fs.mkdirSync(sitePackages, { recursive: true });
  for (const dependency of lock.sentry_python_packages) {
    const wheel = path.join(downloads, dependency.name + '-' + dependency.version + '.whl');
    await download(dependency.url, wheel, dependency.sha256);
    const extract = 'import pathlib,sys,zipfile; root=pathlib.Path(sys.argv[2]).resolve(); z=zipfile.ZipFile(sys.argv[1]); names=z.namelist(); assert all((root/n).resolve().is_relative_to(root) for n in names); z.extractall(root)';
    run(python, ['-B', '-c', extract, wheel, sitePackages]);
  }

  const ffmpegArchive = path.join(downloads, 'ffmpeg-' + lock.ffmpeg.version + '.tar.xz');
  await download(lock.ffmpeg.url, ffmpegArchive, lock.ffmpeg.sha256);
  const ffmpeg = path.join(bundle, 'ffmpeg');
  const receipt = path.join(ffmpeg, 'source/runtime-lock.json');
  const recipe = path.join(__dirname, 'build-ffmpeg.sh');
  const recipeHash = digest(recipe);
  const old = fs.existsSync(receipt) ? JSON.parse(fs.readFileSync(receipt)) : null;
  if (old?.recipe_sha256 !== recipeHash) {
    const source = path.join(build, 'ffmpeg-' + lock.ffmpeg.version);
    if (!fs.existsSync(source)) run('/usr/bin/tar', ['-xJf', ffmpegArchive, '-C', build]);
    run('/bin/bash', [recipe, source, ffmpeg], {
      env: { ...process.env, MACOSX_DEPLOYMENT_TARGET: lock.minimum_macos },
    });
    relocateFFmpeg(ffmpeg);
    fs.copyFileSync(ffmpegArchive, path.join(ffmpeg, 'source', path.basename(ffmpegArchive)));
    fs.copyFileSync(recipe, path.join(ffmpeg, 'source/build-ffmpeg.sh'));
    fs.writeFileSync(receipt, JSON.stringify({ ...lock.ffmpeg, recipe_sha256: recipeHash }, null, 2) + '\n');
  }
  const engine = path.join(bundle, 'engine');
  fs.rmSync(engine, { recursive: true, force: true });
  fs.mkdirSync(engine, { recursive: true });
  const applicationPackage = path.join(sitePackages, 'gopro_video_repair');
  fs.rmSync(applicationPackage, { recursive: true, force: true });
  fs.cpSync(path.join(root, 'src/gopro_video_repair'), applicationPackage, {
    recursive: true, filter: name => !name.includes('__pycache__') && !name.endsWith('.pyc'),
  });
  fs.copyFileSync(path.join(root, 'tools/worker.py'), path.join(engine, 'worker.py'));
  fs.copyFileSync(path.join(root, 'LICENSE'), path.join(engine, 'LICENSE'));
  fs.copyFileSync(path.join(root, 'BUILD-LICENSE'), path.join(ffmpeg, 'source/BUILD-LICENSE'));
  fs.copyFileSync(__filename, path.join(ffmpeg, 'source/prepare-bundle.cjs'));
  fs.copyFileSync(path.join(desktop, 'runtime-lock.json'), path.join(ffmpeg, 'source/desktop-runtime-lock.json'));
  const aboutVersion = cp.execFileSync('cargo', ['about', '--version'], { encoding: 'utf8' }).trim();
  if (aboutVersion !== 'cargo-about 0.9.3') throw new Error('Install cargo-about: cargo install cargo-about --version 0.9.3 --locked --features cli');
  const licenseArchive = path.join(downloads, 'python-license-source.tar.zst');
  await download(lock.python.license_archive.url, licenseArchive, lock.python.license_archive.sha256);
  run('cargo', ['fetch', '--locked', '--target', lock.target, '--manifest-path', path.join(desktop, 'src-tauri/Cargo.toml')]);
  run(path.join(bundle, 'python/bin/python3'), ['-B', path.join(__dirname, 'notices.py'),
    '--bundle', bundle, '--python-archive', licenseArchive]);
  fs.writeFileSync(path.join(bundle, 'manifest.json'), JSON.stringify({ ...lock,
    engine_sha256: digest(path.join(applicationPackage, 'recovery.py')),
    worker_sha256: digest(path.join(applicationPackage, 'worker.py')),
    reporting_sha256: digest(path.join(applicationPackage, 'reporting.py')),
    notices_inputs: { cargo_lock: digest(path.join(desktop, 'src-tauri/Cargo.lock')),
      runtime_lock: digest(path.join(desktop, 'runtime-lock.json')),
      npm_lock: digest(path.join(desktop, 'package-lock.json')),
      sentry_requirements: digest(path.join(root, 'requirements/reporting.txt')),
      python_wheels: Object.fromEntries(lock.sentry_python_packages.map(item => [item.name, item.sha256])) },
    notices_sources: fs.readdirSync(path.join(bundle, 'notices/sources')).sort(),
    build_host: buildHost,
    minimum_macos: lock.minimum_macos,
  }, null, 2) + '\n');
  const iconSource = path.join(desktop, 'icon.png');
  const icons = path.join(build, 'icons', digest(iconSource));
  if (!fs.existsSync(path.join(icons, 'icon.icns')) || !fs.existsSync(path.join(icons, 'icon.png'))) {
    run(path.join(desktop, 'node_modules/.bin/tauri'), ['icon', iconSource, '--output', icons]);
  }
  fs.writeFileSync(configuration, JSON.stringify({ bundle: {
    // Tauri's generic resource copy dereferences aliases. The macOS directory
    // copier preserves relative symlinks and runs before Tauri signs the app.
    resources: [],
    macOS: { minimumSystemVersion: lock.minimum_macos, files: { 'Resources/recovery': bundle } },
    icon: [path.join(icons, 'icon.png'), path.join(icons, 'icon.icns')],
  } }, null, 2) + '\n');
  run(path.join(bundle, 'python/bin/python3'), ['-B', '--version'], { env: { PATH: '/usr/bin:/bin', PYTHONUTF8: '1', PYTHONDONTWRITEBYTECODE: '1' } });
  run(path.join(ffmpeg, 'bin/ffmpeg'), ['-version']);
  run(path.join(ffmpeg, 'bin/ffprobe'), ['-version']);
  console.log('Prepared bundle:', bundle);
  return { build, bundle, configuration };
}

module.exports = { prepare };
if (require.main === module) prepare().catch(error => { console.error(error); process.exitCode = 1; });
