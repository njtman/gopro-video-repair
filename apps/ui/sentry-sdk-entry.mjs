// Keep the browser SDK out of application code except for explicit imports.
// esbuild tree-shakes unused replay, tracing, feedback and metrics features.
export { init, captureException } from '@sentry/browser';
