import { matchingProxy } from './batch-web.mjs';

export const MAX_CLIPS = 32;

export function validateSelections(state, role, selected) {
  if (role === 'output') return;
  const existing = role === 'damaged' ? state.clips.map(clip => clip.damaged)
    : role === 'reference' ? state.references : state.lrvs;
  if (existing.length + selected.length > MAX_CLIPS)
    throw new Error('Choose up to 32 files for each input. Remove a video before adding more.');
  if (role === 'damaged') {
    const names = [...existing, ...selected].map(file => file.name.toLowerCase());
    if (new Set(names).size !== names.length)
      throw Object.assign(new Error('That damaged filename is already selected. Remove it first to replace it, or choose videos with distinct filenames.'), { code: 'duplicate_selection' });
  }
}

export function pairSelections(state) {
  for (const clip of state.clips) {
    clip.reference ||= state.references[0] || null;
    if (!clip.proxyReviewed) {
      const matches = state.lrvs.filter(file => file.name.toLowerCase() === matchingProxy(clip.damaged.name));
      clip.ambiguous = matches.length > 1;
      clip.lrv = matches.length === 1 ? matches[0] : null;
    }
  }
}

export function addSelections(state, role, selected, uid = () => crypto.randomUUID()) {
  validateSelections(state, role, selected);
  if (role === 'output') state.output = selected[0] || state.output;
  else if (role === 'damaged') {
    for (const file of selected) state.clips.push({ client_id: uid(), damaged: file, reference: null, lrv: null });
  } else state[role === 'reference' ? 'references' : 'lrvs'].push(...selected);
  pairSelections(state);
}

export function readyToRecover(state, web) {
  return state.clips.length > 0 && state.clips.every(clip => clip.reference && (!clip.ambiguous || clip.proxyReviewed))
    && (web || Boolean(state.output));
}
