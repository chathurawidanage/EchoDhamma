/**
 * Formats a duration in seconds into a human-readable string (e.g., "1h 25m" or "45m").
 */
export function formatDuration(seconds: number): string {
  if (!seconds || isNaN(seconds)) return '0m';
  
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);

  if (h > 0) {
    return `${h}h ${m}m`;
  }
  return `${m}m`;
}

/**
 * Formats a duration in seconds into a digital timer format (e.g., "01:25:30" or "45:12").
 */
export function formatTimer(seconds: number): string {
  if (isNaN(seconds)) return '00:00';
  
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = Math.floor(seconds % 60);

  const mStr = String(m).padStart(2, '0');
  const sStr = String(s).padStart(2, '0');

  if (h > 0) {
    const hStr = String(h).padStart(2, '0');
    return `${hStr}:${mStr}:${sStr}`;
  }
  return `${mStr}:${sStr}`;
}

/**
 * Parses and formats an RSS pubDate string into a readable local date (e.g. "2026 ජූනි 03").
 * Supports simple local English rendering by default, fallback to simple date.
 */
export function formatDate(dateStr: string): string {
  if (!dateStr) return '';
  try {
    const date = new Date(dateStr);
    if (isNaN(date.getTime())) return dateStr;
    
    // Using simple readable English format
    return date.toLocaleDateString('en-US', {
      year: 'numeric',
      month: 'long',
      day: 'numeric'
    });
  } catch (e) {
    return dateStr;
  }
}

/**
 * Strips HTML tags and normalizes whitespace into plain text.
 */
export function stripHtml(html?: string): string {
  if (!html) return '';
  return html
    .replace(/<[^>]*>/g, ' ')
    .replace(/&nbsp;/g, ' ')
    .replace(/&amp;/g, '&')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/\s+/g, ' ')
    .trim();
}

/**
 * Truncates text to at most `maxLen` characters at a word boundary, appending "..." if trimmed.
 */
export function truncateAtWord(text: string, maxLen = 155): string {
  const clean = text.replace(/\s+/g, ' ').trim();
  if (clean.length <= maxLen) return clean;
  const sliced = clean.slice(0, maxLen - 3);
  const lastSpace = sliced.lastIndexOf(' ');
  const base = lastSpace > maxLen * 0.5 ? sliced.slice(0, lastSpace) : sliced;
  return `${base.trimEnd()}...`;
}
