# DamSak.org SEO Audit Tasks

**Audit Date:** 2026-12-17  
**GSC Property:** `sc-domain:damsak.org`  
**90-Day Baseline (Sep 18 – Dec 17):** 199 clicks | 7,419 impressions | 2.68% CTR | Avg. Pos 7.9  
**28-Day Baseline (Nov 19 – Dec 17):** 85 clicks | 2,443 impressions | 3.48% CTR | Avg. Pos 8.5  
**Audience:** 80.9% Mobile | 86.9% Sri Lanka  
**Sitemap:** `https://damsak.org/sitemap.xml` (2,996 URLs, 0 errors)

---

## Tasks

- [x] **Task 1: Block/redirect raw ebook `.html` source files & question `.json` files**
  - Add permanent (308) redirects in `web/next.config.ts` from `public/ebooks/*/*.html` to their `/ebooks/[book_id]/read/titlepage` canonical routes.
  - Add `X-Robots-Tag: noindex, nofollow` headers for `/ebooks/:path*.html` and `/ebooks/:path*/questions/:file*.json`.
  - Add `Disallow: /ebooks/*/questions/*.json` in `web/public/robots.txt`.

- [x] **Task 2: SSR initial questions in `BookQuestionsClient.tsx`**
  - Compute initial unshuffled questions synchronously for `qaQuestions` state so SSR HTML contains real question content instead of the empty state (`"ප්‍රශ්න සූදානම් කර නොමැත"`).
  - Keep client-side shuffling inside `useEffect` (skipping localhost).

- [x] **Task 3: Fix duplicate content across sub-section `toc-ind-*` reader URLs**
  - Point `alternates.canonical` and `openGraph.url` on sub-heading reader URLs to their parent split chapter URL.
  - Restrict `generateStaticParams` in `ebooks/[book_id]/read/[chapter_id]/page.tsx` and `sitemap.ts` to unique split chapters (`parsedBook.chapters`) instead of every sub-heading anchor.

- [x] **Task 4: Remove internal 307 redirect chains on ebook cards & use `permanentRedirect`**
  - Link directly to `/ebooks/${ebook.id}/read/titlepage` and `/ebooks/${ebook.id}/questions/all` in `EbookCard.tsx`.
  - Replace `redirect()` with `permanentRedirect()` in `ebooks/[book_id]/page.tsx`, `ebooks/[book_id]/read/page.tsx`, and `ebooks/[book_id]/questions/page.tsx`.

- [x] **Task 5: Optimize Thero, Episode, and Ebook chapter titles & meta descriptions for CTR**
  - Add word-boundary truncation so descriptions never cut mid-word.
  - Include high-intent Sinhala & English terms (`ධර්ම දේශනා`, `Audio Podcast`) in Thero titles and richer descriptions in `podcast/[thero_id]/page.tsx`.
  - Shorten Episode titles for mobile SERPs in `podcast/[thero_id]/[episode_id]/page.tsx`.
  - Extract chapter-specific plain-text excerpts for meta descriptions in `ebooks/[book_id]/read/[chapter_id]/page.tsx`.

- [x] **Task 6: Core Web Vitals — Replace render-blocking Google Fonts `@import` & add image dimensions**
  - Migrate `Inter` and `Noto Sans Sinhala` from `globals.css` `@import` to `next/font/google` in `layout.tsx`.
  - Add explicit `width`, `height`, `loading`/`fetchPriority`, and `decoding="async"` to `<img>` tags in `page.tsx`, `podcast/[thero_id]/page.tsx`, `EbookCard.tsx`, and `Navigation.tsx`.

- [x] **Task 7: Add homepage canonical + Twitter metadata & fix `og:image` dimensions**
  - Update `layout.tsx` `openGraph.images` dimensions for `/logo-full.png` to `1200x1200` and add default `twitter` metadata.
  - Export `metadata` on `src/app/page.tsx` with `alternates.canonical: '/'`, `openGraph.url: '/'`, and `twitter` metadata.

- [x] **Task 8: Fix heading hierarchy across all pages**
  - Fix skipped heading levels in `page.tsx` (`h1` → `h2` → `h3`), `podcast/[thero_id]/page.tsx` + `EpisodeCard.tsx` (`h1` → `h2` → `h3`), and `ebooks/page.tsx` + `EbookCard.tsx` (`h1` → `h2`).
  - Fix duplicate `<h1>` in `BookReaderClient.tsx` header by changing `<h1 className={styles.bookTitle}>` to `<span>`.

- [x] **Task 9: Sitemap `lastmod`, pagination indexing, structured data & public boilerplate cleanup**
  - Use actual file `mtime` for ebooks and latest episode `pub_date` for Theros/`/` in `sitemap.ts`.
  - Add `robots: { index: false, follow: true }` and omit duplicate full `ItemList` JSON-LD on paginated Thero pages (`page > 1`).
  - Remove placeholder `FAQPage` JSON-LD from `podcast/[thero_id]/[episode_id]/page.tsx` while keeping `PodcastEpisode`, `Clip`, and `BreadcrumbList`.
  - Remove unused Next.js starter SVGs (`file.svg`, `globe.svg`, `next.svg`, `vercel.svg`, `window.svg`) from `web/public/`.
