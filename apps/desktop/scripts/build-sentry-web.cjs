// SPDX-License-Identifier: MIT
// Produces the first-party browser SDK bundle used by the self-hosted UI.
const path = require('node:path');
const esbuild = require('esbuild');

const root = path.resolve(__dirname, '../../..');
esbuild.buildSync({
  entryPoints: [path.join(root, 'apps/ui/sentry-sdk-entry.mjs')],
  outfile: path.join(root, 'apps/ui/sentry-sdk.js'),
  nodePaths: [path.resolve(__dirname, '../node_modules')],
  bundle: true,
  format: 'esm',
  platform: 'browser',
  target: ['es2020'],
  minify: true,
  treeShaking: true,
  legalComments: 'inline',
});
