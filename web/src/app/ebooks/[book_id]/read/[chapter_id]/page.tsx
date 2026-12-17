import { notFound } from 'next/navigation';
import ebooksData from '@/data/ebooks.json';
import { Ebook } from '@/types';
import BookReaderClient from '@/components/BookReaderClient';
import { parseBookHtml } from '@/lib/ebookParser';
import { stripHtml, truncateAtWord } from '@/utils/format';

interface ReadBookChapterPageProps {
  params: Promise<{ book_id: string; chapter_id: string }>;
}

export default async function ReadBookChapterPage({ params }: ReadBookChapterPageProps) {
  const { book_id, chapter_id } = await params;
  const book = (ebooksData as Ebook[]).find((b) => b.id === book_id);

  if (!book || (!book.pdf_url && !book.epub_url && !book.html_url)) {
    notFound();
  }

  let parsedBook = null;
  if (book.html_url) {
    try {
      parsedBook = await parseBookHtml(book.html_url);
    } catch (e) {
      console.error('Failed to parse ebook HTML:', e);
    }
  }

  if (!parsedBook) {
    notFound();
  }

  // Resolve containing chapter and element scroll anchors on the server
  let activeChapterId = 'titlepage';
  let pendingScrollId: string | null = null;
  let chapterTitle = 'කියවන්න';

  const chapterMatch = parsedBook.chapters.find(c => c.id === chapter_id);
  if (chapterMatch) {
    activeChapterId = chapterMatch.id;
    chapterTitle = chapterMatch.title;
  } else {
    const match = parsedBook.toc.find(t => t.id === chapter_id);
    if (match) {
      chapterTitle = match.title;
      const hasSplitChapter = parsedBook.chapters.some(c => c.id === match.id);
      if (hasSplitChapter) {
        activeChapterId = match.id;
      } else {
        activeChapterId = match.chapterId;
        pendingScrollId = match.id;
      }
    } else {
      // Fallback: search which split chapter contains this element ID
      const containingChapter = parsedBook.chapters.find(
        (c) => c.content.includes(`id="${chapter_id}"`) || c.content.includes(`id='${chapter_id}'`)
      );
      if (containingChapter) {
        activeChapterId = containingChapter.id;
        pendingScrollId = chapter_id;
      }
    }
  }

  const pagePath = `/ebooks/${book_id}/read/${chapter_id}`;
  const pageUrl = `https://damsak.org${pagePath}`;
  const bookUrl = `https://damsak.org/ebooks/${book.id}/read/titlepage`;

  const jsonLd = {
    '@context': 'https://schema.org',
    '@graph': [
      {
        '@type': 'Book',
        '@id': `${bookUrl}#book`,
        name: book.title,
        author: {
          '@type': 'Person',
          name: book.author,
        },
        description: book.description,
        image: `https://damsak.org${book.cover_url}`,
        inLanguage: 'si',
        url: bookUrl,
      },
      {
        '@type': 'Chapter',
        '@id': `${pageUrl}#chapter`,
        name: chapterTitle,
        isPartOf: {
          '@id': `${bookUrl}#book`,
        },
        url: pageUrl,
      },
      {
        '@type': 'BreadcrumbList',
        itemListElement: [
          {
            '@type': 'ListItem',
            position: 1,
            name: 'මුල් පිටුව',
            item: 'https://damsak.org',
          },
          {
            '@type': 'ListItem',
            position: 2,
            name: 'දහම් පොත් එකතුව',
            item: 'https://damsak.org/ebooks',
          },
          {
            '@type': 'ListItem',
            position: 3,
            name: book.title,
            item: bookUrl,
          },
          {
            '@type': 'ListItem',
            position: 4,
            name: chapterTitle,
            item: pageUrl,
          },
        ],
      },
    ],
  };

  return (
    <>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
      />
      <BookReaderClient
        book={book}
        parsedBook={parsedBook}
        initialActiveChapterId={activeChapterId}
        initialPendingScrollId={pendingScrollId}
        initialChapterId={chapter_id}
      />
    </>
  );
}

export async function generateMetadata({ params }: ReadBookChapterPageProps) {
  const { book_id, chapter_id } = await params;
  const book = (ebooksData as Ebook[]).find((b) => b.id === book_id);
  if (!book) {
    return { title: 'Book Not Found' };
  }

  let chapterTitle = 'කියවන්න';
  let canonicalChapterId = chapter_id;
  let chapterExcerpt = '';
  if (book.html_url) {
    try {
      const parsedBook = await parseBookHtml(book.html_url);
      let resolvedChapter = parsedBook.chapters.find(c => c.id === chapter_id);
      if (resolvedChapter) {
        chapterTitle = resolvedChapter.title;
        canonicalChapterId = resolvedChapter.id;
      } else {
        const match = parsedBook.toc.find(t => t.id === chapter_id);
        if (match) {
          chapterTitle = match.title;
          const splitChapter = parsedBook.chapters.find(c => c.id === match.id);
          if (splitChapter) {
            resolvedChapter = splitChapter;
            canonicalChapterId = splitChapter.id;
          } else {
            canonicalChapterId = match.chapterId;
            resolvedChapter = parsedBook.chapters.find(c => c.id === match.chapterId);
          }
        } else {
          const containingChapter = parsedBook.chapters.find(
            (c) => c.content.includes(`id="${chapter_id}"`) || c.content.includes(`id='${chapter_id}'`)
          );
          if (containingChapter) {
            resolvedChapter = containingChapter;
            canonicalChapterId = containingChapter.id;
          }
        }
      }
      if (resolvedChapter && resolvedChapter.id !== 'titlepage' && resolvedChapter.id !== 'colophon') {
        const plain = stripHtml(resolvedChapter.content);
        if (plain.length > 40) {
          chapterExcerpt = truncateAtWord(plain, 155);
        }
      }
    } catch (e) {
      // Ignored
    }
  }

  const canonicalPath = `/ebooks/${book_id}/read/${canonicalChapterId}`;
  const metaDescription = chapterExcerpt || truncateAtWord(`${book.title} - ${chapterTitle}: ${book.description}`, 155);

  return {
    title: `${chapterTitle} - ${book.title} | DamSak.org`,
    description: metaDescription,
    alternates: {
      canonical: canonicalPath,
    },
    openGraph: {
      title: `${chapterTitle} - ${book.title}`,
      description: metaDescription,
      url: canonicalPath,
      type: 'article',
      images: [{ url: book.cover_url }],
    },
    twitter: {
      card: 'summary_large_image',
      title: `${chapterTitle} - ${book.title} | DamSak.org`,
      description: metaDescription,
      images: [book.cover_url],
    },
  };
}

export async function generateStaticParams() {
  const params: { book_id: string; chapter_id: string }[] = [];

  for (const book of ebooksData as Ebook[]) {
    if (book.html_url) {
      try {
        const parsedBook = await parseBookHtml(book.html_url);
        const seenChapterIds = new Set<string>();

        for (const chapter of parsedBook.chapters) {
          if (!seenChapterIds.has(chapter.id)) {
            seenChapterIds.add(chapter.id);
            params.push({
              book_id: book.id,
              chapter_id: chapter.id,
            });
          }
        }
      } catch (err) {
        console.error(`generateStaticParams: Failed to parse ebook ${book.id}`, err);
      }
    }
  }

  return params;
}
