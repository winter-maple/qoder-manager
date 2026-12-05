import type {Metadata, Viewport} from 'next';
import localFont from 'next/font/local';
import {Toaster} from '@/components/ui/sonner';
import {ThemeProvider} from '@/components/common/layout/ThemeProvider';
import {AuthProvider} from '@/lib/auth-context';
import {I18nProvider} from '@/lib/i18n/provider';
import {withBasePath} from '@/lib/base-path';
import './globals.css';

// 字体改为随仓库分发的本地文件：原来用 next/font/google 时，构建期必须联网访问
// fonts.googleapis.com 拉 CSS 与 woff2。GitHub Actions、国内 Docker 构建经常连不上
// （next/font 只会报一句含糊的 `TypeError: Cannot read properties of null`），整个
// next build 直接失败，镜像也就建不出来。字体文件与原先 google 版本同源、同子集
// （latin），appearance 不变，但构建不再依赖外网。
const inter = localFont({
  src: './fonts/Inter-variable.woff2',
  variable: '--font-inter',
  display: 'swap',
  weight: '100 900',
});

const notoSansSC = localFont({
  src: './fonts/NotoSansSC-variable.woff2',
  variable: '--font-noto-sans-sc',
  display: 'swap',
  weight: '300 700',
});

export const viewport: Viewport = {
  colorScheme: 'light dark',
};

export const metadata: Metadata = {
  title: {
    template: '%s - Qoder Manager',
    default: 'Qoder Manager',
  },
  description: 'Qoder Manager - Dual-realm Qoder account pool console and OpenAI/Anthropic compatible gateway',
  // 图标 / 清单的 URL 也要带部署前缀（PR #60 评审补漏）：Next 只给 `_next`
  // 静态资源与 next/link 跳转补 basePath，**不会**改写 metadata 里的这些字符串
  // ——实测子路径部署下产物里仍是 `href="/favicon/..."`，会被请求到域名根（通常是
  // 另一个站点）而 404，表现为「站点图标不见了、PWA 清单取不到」。根路径部署时
  // withBasePath 原样返回，行为不变。
  manifest: withBasePath('/favicon/site.webmanifest'),
  icons: {
    icon: [
      {url: withBasePath('/favicon/icon.svg?v=qm2'), type: 'image/svg+xml'},
      {url: withBasePath('/favicon/favicon-32x32.png?v=qm2'), sizes: '32x32', type: 'image/png'},
      {url: withBasePath('/favicon/favicon-16x16.png?v=qm2'), sizes: '16x16', type: 'image/png'},
    ],
    shortcut: withBasePath('/favicon/favicon.ico?v=qm2'),
    apple: withBasePath('/favicon/apple-touch-icon.png?v=qm2'),
  },
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html
      lang="zh-CN"
      className={`${inter.variable} ${notoSansSC.variable} hide-scrollbar font-sans`}
      suppressHydrationWarning
    >
      <body
        className={`${inter.variable} ${notoSansSC.variable} hide-scrollbar font-sans antialiased`}
      >
        <ThemeProvider
          attribute="class"
          defaultTheme="system"
          enableSystem
          disableTransitionOnChange
        >
          <I18nProvider>
            <AuthProvider>
              {children}
              <Toaster />
            </AuthProvider>
          </I18nProvider>
        </ThemeProvider>
      </body>
    </html>
  );
}
