const { prepare } = require('./prepare-bundle.cjs');
const path = require('node:path');
const cp = require('node:child_process');
const { productName } = require('../src-tauri/tauri.conf.json');
const { minimum_macos: minimumMacOS } = require('../runtime-lock.json');

(async () => {
  const { build, configuration } = await prepare();
  const features = process.env.GOPRO_REPORTING_SMOKE === '1' ? ['--features', 'reporting-smoke'] : [];
  const result = cp.spawnSync(path.resolve(__dirname, '../node_modules/.bin/tauri'),
    ['build', '--bundles', 'app', '--config', configuration, '--ci', ...features, '--', '--locked'], {
      cwd: path.resolve(__dirname, '..'), stdio: 'inherit',
      env: { ...process.env, CARGO_TARGET_DIR: path.join(build, 'target'),
        CARGO_BUILD_JOBS: process.env.CARGO_BUILD_JOBS || '2', MACOSX_DEPLOYMENT_TARGET: minimumMacOS },
    });
  if (result.error) throw result.error;
  if (result.status) throw new Error('Tauri build failed: ' + result.status);
  console.log('Application:', path.join(build, 'target/release/bundle/macos', productName + '.app'));
})().catch(error => { console.error(error); process.exitCode = 1; });
