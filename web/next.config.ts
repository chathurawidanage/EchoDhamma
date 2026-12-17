import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  async redirects() {
    return [
      {
        source: "/ebooks/Abidharma_Margaya/Abidharma_Margaya.html",
        destination: "/ebooks/abidharma-margaya/read/titlepage",
        permanent: true,
      },
      {
        source: "/ebooks/Abi_Dharmaye_Moolika_Karunu/Abi_Dharmaye_Moolika_Karunu.html",
        destination: "/ebooks/abi-dharmaye-moolika-karunu/read/titlepage",
        permanent: true,
      },
      {
        source: "/ebooks/Chathurarya_Sathyaya/Chathurarya_Sathyaya.html",
        destination: "/ebooks/chathurarya-sathyaya/read/titlepage",
        permanent: true,
      },
      {
        source: "/ebooks/Wanchaka_Ha_Chittopaklesha_Dharma/Wanchaka_Ha_Chittopaklesha_Dharma.html",
        destination: "/ebooks/wanchaka-ha-chittopaklesha-dharma/read/titlepage",
        permanent: true,
      },
    ];
  },
  async headers() {
    return [
      {
        source: "/ebooks/:path*.html",
        headers: [
          {
            key: "X-Robots-Tag",
            value: "noindex, nofollow",
          },
        ],
      },
      {
        source: "/ebooks/:path*/questions/:file*.json",
        headers: [
          {
            key: "X-Robots-Tag",
            value: "noindex, nofollow",
          },
        ],
      },
    ];
  },
};

export default nextConfig;
