# Notice generation

`about.toml` configures cargo-about for the desktop target. License choices use
permissive alternatives where available and retain required combined terms.
Transitive dependencies are included; dependencies used only for building or
testing are excluded. The generated browser Sentry bundle is built from the
locked production dependencies in `apps/desktop/package-lock.json`; their
license texts are also included in the acknowledgments. Tools that incorporate
third-party code into the output still need that code's notices.

Two upstream notices omitted from the published crate license files are kept
here and appended to the generated document:

- [objc2 SDK licensing note](https://github.com/madsmtm/objc2/blob/d7d2fa23ceaa5e6096c923b081040e5d81b3b9df/LICENSE.md),
  retained as an upstream qualification, not treated as a finding that app
  distribution is prohibited.
- [alloc-stdlib copyright and BSD terms](https://github.com/dropbox/rust-alloc-no-stdlib/blob/0a81fd6928ea3b33c8cd484aa4575d50ffb98012/LICENSE).

Revisit these notices when changing the affected dependencies. Standard license
texts, crate versions and author attribution come from cargo-about.
