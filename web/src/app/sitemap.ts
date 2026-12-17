import { promises as fs } from 'fs';
import path from 'path';
import { MetadataRoute } from 'next';
import { getTheros } from '@/utils/theros.server';
import { fetchPodcastFeed } from '@/utils/rssParser';
import { getTheroS3BaseUrl } from '@/utils/theros';
import ebooksData from '@/data/ebooks.json';
import { Ebook } from '@/types';
import { parseBookHtml } from '@/lib/ebookParser';

export const revalidate = 86400; // Revalidate sitemap daily (24 hours)

async function getEbookMtime(htmlUrl: string): Promise<Date> {
  try {
    const filePath = path.join(process.cwd(), 'public', htmlUrl);
    const stats = await fs.stat(filePath);
    return stats.mtime;
  } catch {
    return new Date('2026-06-01T00:00:00Z');
  }
}

export default async function sitemap(): Promise<MetadataRoute.Sitemap> {
  const baseUrl = process.env.NEXT_PUBLIC_SITE_URL || 'https://damsak.org';
  const theros = getTheros();
  const ebooks = ebooksData as Ebook[];

  const ebookEntries: MetadataRoute.Sitemap = [];
  let latestEbookDate = new Date('2026-06-01T00:00:00Z');

  // Ebooks reading and questions routes
  for (const book of ebooks) {
    if (book.html_url) {
      try {
        const [parsedBook, bookMtime] = await Promise.all([
          parseBookHtml(book.html_url),
          getEbookMtime(book.html_url),
        ]);
        if (bookMtime > latestEbookDate) {
          latestEbookDate = bookMtime;
        }

        // Add unique split chapter read routes (including titlepage & colophon)
        const seenChapterIds = new Set<string>();
        for (const chapter of parsedBook.chapters) {
          if (!seenChapterIds.has(chapter.id)) {
            seenChapterIds.add(chapter.id);
            ebookEntries.push({
              url: `${baseUrl}/ebooks/${book.id}/read/${chapter.id}`,
              lastModified: bookMtime,
              changeFrequency: 'monthly',
              priority: chapter.id === 'titlepage' ? 0.7 : 0.6,
            });
          }
        }

        // Add questions routes for chapters that have questions
        const hasQuestions = parsedBook.questions && Object.values(parsedBook.questions).some(q => q && q.length > 0);
        if (hasQuestions) {
          ebookEntries.push({
            url: `${baseUrl}/ebooks/${book.id}/questions/all`,
            lastModified: bookMtime,
            changeFrequency: 'weekly',
            priority: 0.6,
          });

          for (const item of parsedBook.toc) {
            const list = parsedBook.questions?.[item.id];
            if (list && Array.isArray(list) && list.length > 0) {
              ebookEntries.push({
                url: `${baseUrl}/ebooks/${book.id}/questions/${item.id}`,
                lastModified: bookMtime,
                changeFrequency: 'weekly',
                priority: 0.6,
              });
            }
          }
        }
      } catch (err) {
        console.error(`Sitemap: Failed to parse ebook HTML for sitemap: ${book.id}`, err);
      }
    }
  }

  const theroEntries: MetadataRoute.Sitemap = [];
  let latestPodcastDate = new Date('2026-06-01T00:00:00Z');

  // Theros and their podcast episodes routes
  for (const thero of theros) {
    let theroLatestDate = new Date('2026-06-01T00:00:00Z');
    const episodeEntries: MetadataRoute.Sitemap = [];

    try {
      const rssUrl = thero.rss || `${getTheroS3BaseUrl(thero)}/${thero.rss_filename}`;
      const episodes = await fetchPodcastFeed(rssUrl);

      for (const episode of episodes) {
        const epDate = episode.pub_date ? new Date(episode.pub_date) : new Date('2026-06-01T00:00:00Z');
        if (!isNaN(epDate.getTime()) && epDate > theroLatestDate) {
          theroLatestDate = epDate;
        }
        episodeEntries.push({
          url: `${baseUrl}/podcast/${thero.id}/${episode.id}`,
          lastModified: isNaN(epDate.getTime()) ? theroLatestDate : epDate,
          changeFrequency: 'monthly',
          priority: 0.5,
        });
      }
    } catch (err) {
      console.error(`Sitemap: Failed to parse episodes for Thero: ${thero.id}`, err);
    }

    if (theroLatestDate > latestPodcastDate) {
      latestPodcastDate = theroLatestDate;
    }

    theroEntries.push({
      url: `${baseUrl}/podcast/${thero.id}`,
      lastModified: theroLatestDate,
      changeFrequency: 'daily',
      priority: 0.8,
    });
    theroEntries.push(...episodeEntries);
  }

  const siteLatestDate = latestPodcastDate > latestEbookDate ? latestPodcastDate : latestEbookDate;

  const rootEntries: MetadataRoute.Sitemap = [
    {
      url: baseUrl,
      lastModified: siteLatestDate,
      changeFrequency: 'daily',
      priority: 1.0,
    },
    {
      url: `${baseUrl}/ebooks`,
      lastModified: latestEbookDate,
      changeFrequency: 'weekly',
      priority: 0.8,
    },
  ];

  return [...rootEntries, ...ebookEntries, ...theroEntries];
}
