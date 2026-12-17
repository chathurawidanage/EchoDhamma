import { notFound } from 'next/navigation';
import Link from 'next/link';
import { getTheros, getTheroById } from '@/utils/theros.server';
import { getTheroS3BaseUrl } from '@/utils/theros';
import { fetchPodcastFeed } from '@/utils/rssParser';
import { truncateAtWord } from '@/utils/format';
import EpisodeList from '@/components/EpisodeList';
import { 
  YoutubeIcon, 
  SpotifyIcon, 
  ApplePodcastIcon, 
  AmazonMusicIcon, 
  PocketCastsIcon
} from '@/components/Icons';
import styles from './page.module.css';

export const revalidate = 3600;

export async function generateStaticParams() {
  const theros = getTheros();
  return theros.map((t) => ({ thero_id: t.id }));
}

interface TheroPageProps {
  params: Promise<{ thero_id: string }>;
  searchParams?: Promise<{ page?: string }>;
}

export default async function TheroPage({ params, searchParams }: TheroPageProps) {
  const { thero_id } = await params;
  const { page } = (await searchParams) || {};
  const currentPage = Math.max(1, parseInt(page || '1', 10));

  const thero = getTheroById(thero_id);

  if (!thero) {
    notFound();
  }

  // Resolve RSS URL from config or S3 fallback
  const rssUrl = thero.rss || `${getTheroS3BaseUrl(thero)}/${thero.rss_filename}`;
  
  // Fetch episodes from S3 XML
  const episodes = await fetchPodcastFeed(rssUrl);

  const initialLetters = thero.name
    .split(' ')
    .filter(n => !n.startsWith('Ven.') && !n.startsWith('Thero') && !n.startsWith('අති') && !n.startsWith('පූජ්‍ය'))
    .map(n => n[0])
    .join('') || 'Ven';

  const providers = thero.podcast.providers || {};
  const queryTitle = encodeURIComponent(thero.name);
  
  const spotifyUrl = providers.spotify || `https://open.spotify.com/search/${queryTitle}`;
  const appleUrl = providers.apple || `https://podcasts.apple.com/us/search?term=${queryTitle}`;
  const amazonUrl = providers.amazon || `https://music.amazon.com/search/${queryTitle}`;

  const displayName = thero.name_sinhala 
    ? `${thero.name_sinhala} (${thero.name})` 
    : thero.name;

  const logoUrl = thero.podcast.image_url.startsWith('http')
    ? thero.podcast.image_url
    : `${getTheroS3BaseUrl(thero)}/${thero.podcast.image_url}`;

  const seriesUrl = `https://damsak.org/podcast/${thero.id}`;

  // Structured Data (JSON-LD) for PodcastSeries and full ItemList crawl discovery
  const graphNodes: any[] = [
    {
      '@type': 'PodcastSeries',
      '@id': `${seriesUrl}#series`,
      url: seriesUrl,
      name: displayName,
      description: thero.podcast.description,
      image: logoUrl,
      author: {
        '@type': 'Person',
        name: displayName,
      },
      webFeed: rssUrl,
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
          name: displayName,
          item: seriesUrl,
        },
      ],
    },
    ...(currentPage === 1
      ? [
          {
            '@type': 'ItemList',
            name: `${displayName} - සියලු ධර්ම දේශනා එකතුව`,
            numberOfItems: episodes.length,
            itemListElement: episodes.map((ep, idx) => ({
              '@type': 'ListItem',
              position: idx + 1,
              name: ep.clean_title || ep.display_title || ep.title,
              url: `https://damsak.org/podcast/${thero.id}/${ep.id}`,
            })),
          },
        ]
      : []),
  ];

  const jsonLd = {
    '@context': 'https://schema.org',
    '@graph': graphNodes,
  };

  return (
    <>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
      />
      <div className={styles.container}>
        <header className={styles.header}>
          <Link href="/" className={styles.backLink}>
            ← මුල් පිටුවට <span className="english-sub">Back to Home</span>
          </Link>
        </header>

        <div className={styles.profileSection}>
          <div className={styles.avatar}>
            {thero.podcast.image_url ? (
              <img 
                src={logoUrl} 
                alt={thero.name_sinhala || thero.name}
                className={styles.avatarImg}
                width={140}
                height={140}
                fetchPriority="high"
              />
            ) : (
              initialLetters
            )}
          </div>
          
          <div className={styles.profileInfo}>
            <h1 className={styles.theroName}>
              {thero.name_sinhala || thero.name}
              {thero.name_sinhala && (
                <span className={styles.englishNameSub}>{thero.name}</span>
              )}
            </h1>
            <p className={styles.podcastDesc}>{thero.podcast.description}</p>
            
            <div className={styles.platformRow}>
              {thero.youtube_channel_urls?.[0] && (
                <a 
                  href={thero.youtube_channel_urls[0]} 
                  target="_blank" 
                  rel="noopener noreferrer" 
                  className={`${styles.platformBtn} ${styles.youtube}`}
                  id="platform-youtube-btn"
                >
                  <YoutubeIcon size={16} /> watch on youtube
                </a>
              )}
              
              <a 
                href={spotifyUrl} 
                target="_blank" 
                rel="noopener noreferrer" 
                className={`${styles.platformBtn} ${styles.spotify}`}
                id="platform-spotify-btn"
              >
                <SpotifyIcon size={16} /> Spotify
              </a>
              
              <a 
                href={appleUrl} 
                target="_blank" 
                rel="noopener noreferrer" 
                className={`${styles.platformBtn} ${styles.apple}`}
                id="platform-apple-btn"
              >
                <ApplePodcastIcon size={16} /> Apple Podcast
              </a>

              <a 
                href={amazonUrl} 
                target="_blank" 
                rel="noopener noreferrer" 
                className={`${styles.platformBtn} ${styles.amazon}`}
                id="platform-amazon-btn"
              >
                <AmazonMusicIcon size={16} /> Amazon Music
              </a>

              {providers.pocketcasts && (
                <a 
                  href={providers.pocketcasts} 
                  target="_blank" 
                  rel="noopener noreferrer" 
                  className={`${styles.platformBtn} ${styles.pocket}`}
                  id="platform-pocket-btn"
                >
                  <PocketCastsIcon size={16} /> Pocket Casts
                </a>
              )}
            </div>
          </div>
        </div>

        <section className={styles.episodesSection}>
          <h2 className={styles.sectionTitle}>
            ධර්ම දේශනා එකතුව <span className="english-sub">Episodes</span>
          </h2>
          <EpisodeList 
            episodes={episodes} 
            theroId={thero_id} 
            currentPage={currentPage}
          />
        </section>
      </div>
    </>
  );
}

export async function generateMetadata({ params, searchParams }: TheroPageProps) {
  const { thero_id } = await params;
  const { page } = (await searchParams) || {};
  const pageNum = Math.max(1, parseInt(page || '1', 10));

  const thero = getTheroById(thero_id);
  if (!thero) {
    return { title: 'Thero Not Found' };
  }

  const logoUrl = thero.podcast.image_url.startsWith('http')
    ? thero.podcast.image_url
    : `${getTheroS3BaseUrl(thero)}/${thero.podcast.image_url}`;

  const displayName = thero.name_sinhala 
    ? `${thero.name_sinhala} (${thero.name})` 
    : thero.name;
  const seoSubject = thero.name_sinhala
    ? `${thero.name_sinhala} ධර්ම දේශනා (${thero.name})`
    : `${thero.name} Dhamma Deshana`;
  const pagePath = pageNum > 1 ? `/podcast/${thero_id}?page=${pageNum}` : `/podcast/${thero_id}`;
  const titleText = pageNum > 1 
    ? `${seoSubject} - පිටුව ${pageNum} | DamSak.org`
    : `${seoSubject} - Audio Podcast | DamSak.org`;
  const descPrefix = `${thero.name_sinhala || thero.name}ගේ ධර්ම දේශනා (Sinhala Dhamma Deshana) Audio Podcast ලෙස නොමිලේ ශ්‍රවණය කරන්න — Spotify, Apple Podcasts සහ DamSak.org හරහා.`;
  const descText = truncateAtWord(`${descPrefix} ${thero.podcast.description}`, 160);

  return {
    title: titleText,
    description: descText,
    ...(pageNum > 1
      ? {
          robots: {
            index: false,
            follow: true,
          },
        }
      : {}),
    alternates: {
      canonical: pagePath,
    },
    openGraph: {
      title: titleText,
      description: descText,
      url: pagePath,
      images: [
        {
          url: logoUrl,
          width: 1200,
          height: 1200,
          alt: displayName,
        },
      ],
    },
    twitter: {
      card: 'summary_large_image',
      title: titleText,
      description: descText,
      images: [logoUrl],
    },
  };
}
