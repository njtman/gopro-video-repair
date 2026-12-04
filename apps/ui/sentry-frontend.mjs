// Browser reporting is loaded only after the user enables it. The Sentry
// browser SDK bundle is first-party static content, never a third-party CDN.
let sentry = null;
let enabled = false;
let listenersInstalled = false;
let component = 'web-ui';

function sanitize(event) {
  if (!enabled) return null;
  event.message = 'Uncaught web interface error';
  event.user = undefined;
  event.request = undefined;
  event.server_name = undefined;
  event.transaction = undefined;
  event.culprit = undefined;
  event.breadcrumbs = [];
  event.extra = {};
  event.tags = { component };
  event.contexts = {};
  for (const exception of event.exception?.values || []) {
    exception.type = 'Error';
    exception.value = 'Web interface error';
    exception.rawStacktrace = undefined;
    if (exception.stacktrace?.frames) {
      exception.stacktrace.frames = exception.stacktrace.frames.map(frame => ({
        function: frame.function,
        lineno: frame.lineno,
        colno: frame.colno,
        in_app: frame.in_app,
      }));
    }
  }
  return event;
}

function capture(error) {
  if (enabled && sentry && error instanceof Error) {
    try { sentry.captureException(error); } catch { /* Recovery must remain unaffected. */ }
  }
}

function installListeners() {
  if (listenersInstalled) return;
  listenersInstalled = true;
  globalThis.addEventListener('error', event => capture(event.error));
  globalThis.addEventListener('unhandledrejection', event => capture(event.reason));
}

export async function enableFrontendReporting(dsn, sourceComponent, metadata = {}) {
  if (typeof dsn !== 'string' || dsn.length === 0) return false;
  component = sourceComponent === 'desktop-ui' ? 'desktop-ui' : 'web-ui';
  if (!sentry) {
    try {
      sentry = await import('./sentry-sdk.js');
      sentry.init({
        dsn,
        environment: ['development', 'beta', 'production'].includes(metadata.environment) ? metadata.environment : 'development',
        release: metadata.release,
        defaultIntegrations: false,
        sendDefaultPii: false,
        sendClientReports: false,
        tracesSampleRate: 0,
        beforeSend: sanitize,
        beforeBreadcrumb: () => null,
      });
    } catch {
      sentry = null;
      return false;
    }
  }
  enabled = true;
  installListeners();
  return true;
}

export function disableFrontendReporting() {
  enabled = false;
}
