// Platform file access and transport stay outside the shared recovery view.
import { adapter as local } from './local-adapter.js';
import { WebAdapter } from './web-adapter.mjs';

export const adapter = local.available ? local
  : /^https?:$/.test(globalThis.location?.protocol || '') ? new WebAdapter()
  : local;
