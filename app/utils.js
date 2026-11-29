/** @param {Date | string | number} timestamp */
export function getRelativeTimeString(timestamp) {
  const now = new Date();
  const date = new Date(timestamp);
  const diffInSeconds = Math.floor((now.getTime() - date.getTime()) / 1000);
  const diffInMinutes = Math.floor(diffInSeconds / 60);
  const diffInHours = Math.floor(diffInMinutes / 60);
  const diffInDays = Math.floor(diffInHours / 24);

  if (diffInSeconds < 10) return 'just now';
  if (diffInSeconds < 60) return `${diffInSeconds} seconds ago`;
  if (diffInMinutes < 60) return `${diffInMinutes} minutes ago`;
  if (diffInHours < 24) return `${diffInHours} hours ago`;
  return `${diffInDays} days ago`;
} 
// The schedule runs hourly, so a last sync older than this means runs were missed
const OVERDUE_MS = 3 * 60 * 60 * 1000;

/** @param {Date | string | number} timestamp */
export function isSyncOverdue(timestamp) {
  return Date.now() - new Date(timestamp).getTime() > OVERDUE_MS;
}
