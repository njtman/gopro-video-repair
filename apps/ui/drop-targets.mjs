export const dropRoles = ['damaged', 'reference', 'lrv'];

export function dropTargetAt(document, position) {
  if (!position || !Number.isFinite(position.x) || !Number.isFinite(position.y) ||
      position.x < 0 || position.y < 0) return null;
  const target = document.elementFromPoint(position.x, position.y)?.closest('[data-drop-role]');
  return target && dropRoles.includes(target.dataset.dropRole) ? target : null;
}
