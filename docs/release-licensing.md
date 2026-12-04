# Distribution licenses

The application code and original icon use PolyForm Noncommercial 1.0.0; see
`LICENSE` and [commercial-use policy](commercial-licensing.md).
The rebuild/relocation files listed in `BUILD-LICENSE` retain MIT terms; that
license accompanies the bundled build materials. Third-party components retain
their own licenses. Changing our application
license does not change those components' rights or obligations.

## Included with the macOS app

Settings → **Licenses & acknowledgments** opens a local document containing
license texts, copyright/author attribution and source information. The file is
`Contents/Resources/recovery/notices/ACKNOWLEDGMENTS.txt` inside the app.

- Python native dependency notices come from the matching, hash-pinned standalone
  build. Python, pip and vendor notices remain in the runtime and are included in
  the consolidated document. Vendored Python sources and certificate data remain
  available in `recovery/python/lib/python3.15/site-packages/pip/_vendor`.
- Rust notices are generated with cargo-about from Cargo.lock for Apple Silicon.
  Original additional NOTICE files and the Rust standard-library copyright report
  are included. Identical texts are consolidated while retaining attribution.
  Sources for included MPL crates are in `notices/sources`; those source files
  remain available under MPL 2.0. Other crates' source archives are not bundled.
- FFmpeg uses shared libraries under LGPL 2.1 or later, without GPL, nonfree or
  version-3 options. Its matching unmodified source tarball, configure log and
  build recipe are already included in `recovery/ffmpeg/source`. Keep them with
  the distributed app. The acknowledgments identify FFmpeg and its license.

macOS supplies system fonts, WebKit and platform frameworks. We do not bundle
those, Node, the Tauri CLI or the compiler toolchain. Dependencies used only for
building/testing are excluded unless their code is incorporated into the app.
The original objc2 SDK licensing qualification is preserved as an upstream
notice; it is not treated as proof that distributing this app is prohibited.
Docker distributions retain their own existing source and notice materials.

## Updating dependencies and releasing

Install the notice generator with `cargo install cargo-about --version 0.9.3 --locked --features cli`.
The Rust toolchain needs the `rust-docs` component for its copyright report.
Normal desktop builds regenerate the document automatically; there is no
inventory lockfile or separate review/override mode. When updating dependencies,
review any new license terms, generator warnings and the resulting notices.

Before distributing the final signed app, run:

```sh
python3 -B tests/check_desktop_bundle.py "/path/to/GoPro Video Repair.app" --distribution
```

This checks document presence, dependency freshness, required source files and
the shipped FFmpeg configuration, alongside signing/linking and recovery tests.
It is a packaging check, not a legal certification. Keep all bundled notice and
source materials when creating the release download. Follow the
[signing workflow](development.md#signing-a-download). The current supported target is Apple Silicon on macOS
27 or later, validated on the maintainer's macOS 27.2.1 Mac; macOS 26 and Intel
are outside the supported range.

## Replacing FFmpeg

The application adds no restriction on modifying the LGPL components or reverse
engineering them to debug those modifications. In a copy of the app, rebuild
FFmpeg using its included source and `build-ffmpeg.sh`. `prepare-bundle.cjs`
shows the library relocation to `@loader_path` / `@executable_path/../lib`.
Replace `recovery/ffmpeg/bin` and `lib`, retaining compatible names and symlinks.
Changes invalidate the original signature: sign replacement Mach-O files ad hoc
with `codesign --force --sign - FILE`, then sign your local modified app with
`codesign --force --deep --sign - "Modified.app"`. Verify the signature and run
a recovery. That local signature is not the original developer's identity.

Upstream guidance: [FFmpeg](https://ffmpeg.org/legal.html),
[MPL](https://www.mozilla.org/en-US/MPL/2.0/FAQ/),
[cargo-about](https://embarkstudios.github.io/cargo-about/).
