// Human-readable diagnostics are deliberately separate from recovery state.
// Keep both retained and rendered text bounded, including when updates pause.
import { t } from './i18n.mjs';

export class DiagnosticBuffer {
  constructor(limit = 65536) { this.limit = limit; this.reset(); }

  reset() {
    this.text = '';
    this.trimmed = false;
    this.streamed = false;
    this.sequence = 0;
  }

  append(text) {
    if (typeof text !== 'string' || !text) return false;
    this.text += text;
    if (this.text.length > this.limit) {
      let start = this.text.length - this.limit;
      // Never retain only the low half of a UTF-16 surrogate pair.
      const code = this.text.charCodeAt(start);
      if (code >= 0xdc00 && code <= 0xdfff) start += 1;
      this.text = this.text.slice(start);
      this.trimmed = true;
    }
    return true;
  }

  appendStream(event) {
    if (!Number.isSafeInteger(event.sequence) || event.sequence <= this.sequence ||
        typeof event.text !== 'string' || !event.text) return false;
    this.streamed = true;
    this.sequence = event.sequence;
    return this.append(event.text);
  }

  settle(tail) {
    // The supervisor also returns its tail for older clients. Streaming it
    // again would duplicate diagnostics in current clients.
    return !this.streamed && this.append(tail ? '\n' + tail : '');
  }
}

export function isAtBottom(viewport) {
  return viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight <= 12;
}

export class DiagnosticView {
  constructor({ viewport, latest, note, details,
    schedule = callback => globalThis.requestAnimationFrame(callback) }) {
    Object.assign(this, { viewport, latest, note, details, schedule });
    this.buffer = new DiagnosticBuffer();
    this.follow = true;
    this.pending = false;
    this.scheduled = false;
    viewport.addEventListener('scroll', () => {
      if (!viewport.clientHeight) return;
      this.follow = isAtBottom(viewport);
      if (this.follow && this.pending) this.queue();
      this.updateNotice();
    });
    latest.addEventListener('click', () => {
      this.jumpToLatest();
      // The button hides when following resumes. Preserve keyboard focus in
      // the scrollable output rather than leaving it on a hidden control.
      viewport.focus({ preventScroll: true });
    });
    details.addEventListener('toggle', () => {
      if (details.open && this.follow) this.queue();
    });
    globalThis.addEventListener?.('gopro-language-change', () => this.updateNotice());
  }

  reset() {
    this.buffer.reset();
    this.follow = true;
    this.pending = false;
    this.viewport.textContent = '';
    this.viewport.scrollTop = 0;
    this.updateNotice();
  }

  append(text) { if (this.buffer.append(text)) this.changed(); }
  stream(event) { if (this.buffer.appendStream(event)) this.changed(); }
  settle(tail) { if (this.buffer.settle(tail)) this.changed(); }

  changed() {
    this.pending = true;
    // When reading/copying older output, leave the DOM and scroll position
    // untouched. The bounded buffer keeps collecting until following resumes.
    if (this.follow) this.queue();
    this.updateNotice();
  }

  queue() {
    if (this.scheduled) return;
    this.scheduled = true;
    const render = () => {
      this.scheduled = false;
      if (!this.follow) return;
      this.viewport.textContent = this.buffer.text;
      this.viewport.scrollTop = this.viewport.scrollHeight;
      this.pending = false;
      this.updateNotice();
    };
    try { this.schedule(render); }
    catch {
      // Diagnostic delivery must not break structured recovery events or leave
      // the render queue permanently latched if frame scheduling fails.
      this.scheduled = false;
      render();
    }
  }

  jumpToLatest() {
    this.follow = true;
    this.queue();
  }

  updateNotice() {
    this.latest.hidden = this.follow;
    this.latest.textContent = t(this.pending ? 'Jump to latest · New output' : 'Jump to latest');
    const note = !this.follow && this.pending
      ? 'New output is paused while you read. Jump to latest to resume.'
      : this.buffer.trimmed ? 'Older log output was trimmed to keep memory bounded.' : '';
    this.note.textContent = t(note);
    this.note.hidden = !this.note.textContent;
  }
}
