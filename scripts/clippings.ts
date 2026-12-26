import { writeFile, mkdir } from 'node:fs/promises';
import { Readability } from '@mozilla/readability';
import { parseHTML } from 'linkedom';
import TurndownService from 'turndown';
import type { AIClient, ScoredArticle } from './types.ts';
import { parseJsonResponse, runWithConcurrency } from './utils.ts';

const ARTICLE_FETCH_TIMEOUT_MS = 20_000;
// Hy-MT2 1.8B 上下文 32k。输入+译文大约对半分，按字符预算尽量填满，再开 8 路并发。
const TRANSLATE_BATCH = 64;
const TRANSLATE_CHAR_BUDGET = 14000;
// Android/Linux 文件名上限为 255 字节（UTF-8）。留足 YYYYMMDD-、-2、.md 的余量。
const MAX_FILENAME_BYTES = 210;

type Block = { type: 'code' | 'text'; content: string };

const turndown = new TurndownService({ headingStyle: 'atx', codeBlockStyle: 'fenced', bulletListMarker: '-' });
turndown.remove(['script', 'style', 'nav', 'footer', 'aside', 'iframe', 'form', 'noscript']);

function formatDateCompact(date = new Date()): string {
  const y = date.getFullYear();
  const m = String(date.getMonth() + 1).padStart(2, '0');
  const d = String(date.getDate()).padStart(2, '0');
  return `${y}${m}${d}`;
}

function truncateUtf8(text: string, maxBytes: number): string {
  if (Buffer.byteLength(text, 'utf8') <= maxBytes) return text;
  let result = '';
  let bytes = 0;
  for (const ch of text) {
    const chBytes = Buffer.byteLength(ch, 'utf8');
    if (bytes + chBytes > maxBytes) break;
    result += ch;
    bytes += chBytes;
  }
  return result.trim();
}

/** Android / FAT / MediaStore 友好的文件名：去掉冒号、竖线等，并按 UTF-8 字节数兜底 */
function sanitizeFilename(title: string, maxBytes = MAX_FILENAME_BYTES): string {
  const cleaned = title
    .normalize('NFKC') // 全角 ：｜ 等转为半角后再剔除
    .replace(/[\u0000-\u001f\u007f\u200b-\u200f\ufeff]/g, '') // 控制符 / 零宽字符
    .replace(/[<>:"/\\|?*#%{}$!`'=+@&;]/g, '') // Windows/Android 非法与易出问题字符
    .replace(/[\uFF1A\uFF5C\uFF0F\uFE63\uFE31\uFE32]/g, '') // 残留全角冒号、竖线、斜线等
    .replace(/[.．。]+$/g, '') // 后缀前勿以点结尾（Android 易出问题）
    .replace(/[\s\u3000]+/g, ' ') // 含全角空格，压成单个半角空格
    .trim()
    .replace(/[.．\s]+$/g, '') // 再清一次尾部点/空白，避免 `.md` 前多空格
    .slice(0, 120)
    .trim();
  const bounded = truncateUtf8(cleaned, maxBytes).replace(/[.．\s]+$/g, '').trim();
  return bounded || 'untitled';
}

/** 标题超过 Android/Linux 255 字节安全上限时，先让大模型总结成简短标题作为文件名 */
async function summarizeTitleForFilename(title: string, aiClient: AIClient): Promise<string> {
  const cleaned = (title || '').replace(/\s+/g, ' ').trim();
  if (!cleaned || Buffer.byteLength(cleaned, 'utf8') <= MAX_FILENAME_BYTES) {
    return cleaned;
  }
  const prompt =
    '你是技术编辑。下面这篇文章标题太长，无法直接作为手机端文件名。' +
    '请在不丢失核心主题的前提下，把它精炼总结为一个 35 字以内的简短中文标题。' +
    '只返回总结后的标题一行，不要引号、书名号、序号或任何解释。\n\n' +
    cleaned;
  try {
    const raw = (await aiClient.call(prompt)).trim();
    const firstLine = raw.split(/\r?\n/)[0]?.trim().replace(/^["'“”《》【】]+|["'“”《》【】]+$/g, '').trim() || '';
    if (firstLine) return firstLine;
  } catch (err) {
    console.warn(`[digest] 长标题总结失败，回退字节截断: ${err instanceof Error ? err.message : String(err)}`);
  }
  return cleaned;
}

function parseBlocks(markdown: string): Block[] {
  const blocks: Block[] = [];
  const lines = markdown.split('\n');
  let buf: string[] = [];
  let i = 0;
  const flush = () => {
    const content = buf.join('\n').trimEnd();
    buf = [];
    if (content.trim()) blocks.push({ type: 'text', content });
  };
  while (i < lines.length) {
    const line = lines[i]!;
    if (line.trim().startsWith('```')) {
      flush();
      const code = [line];
      i++;
      while (i < lines.length) {
        code.push(lines[i]!);
        if (lines[i]!.trim().startsWith('```') && code.length > 1) { i++; break; }
        i++;
      }
      blocks.push({ type: 'code', content: code.join('\n') });
      continue;
    }
    if (!line.trim()) { flush(); i++; continue; }
    buf.push(line);
    i++;
  }
  flush();
  return blocks;
}

function stripForLang(text: string): string {
  return text.replace(/!\[[^\]]*\]\([^)]*\)/g, '').replace(/\[([^\]]*)\]\([^)]*\)/g, '$1').replace(/`[^`]+`/g, '')
    .replace(/^#{1,6}\s+/gm, '').replace(/^[-*+]\s+/gm, '').replace(/^\d+\.\s+/gm, '')
    .replace(/[#>*_\[\]()!~`|]/g, '').replace(/\s+/g, '').trim();
}

function countChinese(text: string): number {
  return (text.match(/[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]/g) || []).length;
}

function countLetters(text: string): number {
  return (text.match(/[a-zA-Z\u0400-\u04ff\u00C0-\u024F\u1E00-\u1EFF\u0370-\u03ff\u0590-\u05ff\u0600-\u06ff\u0900-\u097f\u3040-\u30ff\uac00-\ud7af]/g) || []).length;
}

function isChinese(text: string, ratio = 0.2): boolean {
  const plain = stripForLang(text);
  if (!plain) return false;
  const cn = countChinese(plain);
  if (!cn) return false;
  const letters = cn + countLetters(plain);
  return letters > 0 && cn / letters >= ratio;
}

function shouldTranslate(content: string): boolean {
  const plain = content.replace(/^#{1,6}\s+/, '').trim();
  return plain.length >= 8 && !isChinese(content) && !/^!\[.*\]\(.*\)$/.test(plain) && !/^https?:\/\//.test(plain) && countLetters(plain) >= 4;
}

function parseMarkedTranslations(raw: string, expected: number): string[] {
  const out = new Array<string>(expected).fill('');
  const parts = raw.split(/\[\[(\d+)\]\]/);
  // split 结果: [pre, idx, text, idx, text, ...]
  for (let i = 1; i + 1 < parts.length; i += 2) {
    const index = Number.parseInt(parts[i] || '', 10);
    if (!Number.isFinite(index) || index < 0 || index >= expected) continue;
    const text = (parts[i + 1] || '').trim();
    if (text) out[index] = text;
  }
  return out;
}

async function translateBlocks(blocks: string[], aiClient: AIClient): Promise<string[]> {
  if (!blocks.length) return [];
  // Hy-MT 适合按 [[序号]] 标记翻译，不要逼它吐 JSON（否则解析失败会整批空译）。
  const prompt = [
    '你是沉浸式翻译助手。下面每个 [[序号]] 对应一个原文段落，请逐段译成中文。',
    '必须原样保留每一个 [[序号]]，该段译文紧跟在自己的标记后面。',
    '一段只译一段：不要合并，不要拆开，不要调换顺序，不要漏序号。',
    '不要重复原文，不要输出解释。保留链接、图片和 Markdown 格式。已是中文的段落，标记后留空。',
    '',
    blocks.map((block, index) => `[[${index}]]\n${block}`).join('\n\n'),
  ].join('\n');
  try {
    const raw = await aiClient.call(prompt);
    const marked = parseMarkedTranslations(raw, blocks.length);
    if (marked.some(Boolean)) return marked;
    // 兜底：偶发模型仍回 JSON
    try {
      const parsed = parseJsonResponse<{ translations: Array<{ index: number; text: string }> }>(raw);
      const out = new Array<string>(blocks.length).fill('');
      for (const item of parsed.translations || []) {
        if (item.index >= 0 && item.index < blocks.length && item.text) out[item.index] = item.text.trim();
      }
      return out;
    } catch {
      return blocks.map(() => '');
    }
  } catch {
    return blocks.map(() => '');
  }
}

async function addBilingualTranslation(
  markdown: string,
  aiClient: AIClient,
  options?: { translateBatch?: number; translateConcurrency?: number }
): Promise<string> {
  const blocks = parseBlocks(markdown);
  const allText = blocks.filter(b => b.type === 'text').map(b => b.content).join('\n');
  if (!allText.trim() || isChinese(allText, 0.35)) return markdown;

  const jobs: Array<{ idx: number; content: string }> = [];
  blocks.forEach((block, idx) => { if (block.type === 'text' && shouldTranslate(block.content)) jobs.push({ idx, content: block.content }); });
  if (!jobs.length) return markdown;

  const translateBatch = options?.translateBatch ?? TRANSLATE_BATCH;
  const translateConcurrency = options?.translateConcurrency ?? 8;
  const batches: Array<Array<{ idx: number; content: string }>> = [];
  let current: Array<{ idx: number; content: string }> = [];
  let currentChars = 0;
  for (const job of jobs) {
    const next = currentChars + job.content.length;
    if (current.length && (current.length >= translateBatch || next > TRANSLATE_CHAR_BUDGET)) {
      batches.push(current);
      current = [];
      currentChars = 0;
    }
    current.push(job);
    currentChars += job.content.length;
  }
  if (current.length) batches.push(current);

  const translations = new Map<number, string>();
  await runWithConcurrency(batches.length, translateConcurrency, async (batchIndex) => {
    const batch = batches[batchIndex]!;
    const translated = await translateBlocks(batch.map(j => j.content), aiClient);
    batch.forEach((job, i) => {
      const text = translated[i]?.trim();
      if (text && text !== job.content.trim()) translations.set(job.idx, text);
    });
  });

  return blocks.flatMap((block, idx) => {
    const zh = translations.get(idx);
    return zh ? [block.content, '', zh] : [block.content];
  }).join('\n\n').replace(/\n{3,}/g, '\n\n').trim();
}

function extractMarkdownFromHtml(html: string): string | null {
  const article = new Readability(parseHTML(html).document, { charThreshold: 100 }).parse();
  if (!article?.content) return null;
  const md = turndown.turndown(article.content).replace(/\n{3,}/g, '\n\n').trim();
  return md.length > 100 ? md : null;
}

async function fetchArticleMarkdown(url: string): Promise<string | null> {
  try {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), ARTICLE_FETCH_TIMEOUT_MS);
    const response = await fetch(url, {
      signal: controller.signal,
      headers: { 'User-Agent': 'AI-Daily-Digest/1.0', Accept: 'text/html,application/xhtml+xml,text/markdown,text/plain,*/*' },
      redirect: 'follow',
    });
    clearTimeout(timeout);
    if (!response.ok) return null;
    const body = await response.text();
    if (response.headers.get('content-type')?.includes('text/markdown') || url.endsWith('.md')) {
      const md = body.trim();
      return md.length > 100 ? md : null;
    }
    return extractMarkdownFromHtml(body);
  } catch {
    return null;
  }
}

function yamlQuote(value: string): string {
  return `"${value.replace(/\\/g, '\\\\').replace(/"/g, '\\"').replace(/\n/g, ' ').trim()}"`;
}

function buildClippingMarkdown(article: ScoredArticle, content: string): string {
  const titleZh = (article.titleZh || article.title || 'untitled').trim();
  const titleOriginal = (article.title || titleZh).trim();
  const published = article.pubDate.toISOString().slice(0, 10);
  const created = new Date().toISOString().slice(0, 10);
  return [
    '---',
    `title: ${yamlQuote(titleZh)}`,
    `title_original: ${yamlQuote(titleOriginal)}`,
    `source_name: ${yamlQuote(article.sourceName || '')}`,
    `source: ${yamlQuote(article.link)}`,
    `published: ${published}`,
    `created: ${created}`,
    'tags:',
    '  - clipping',
    '---',
    '',
    content.trim(),
    '',
  ].join('\n');
}

export async function saveArticleClippings(
  articles: ScoredArticle[],
  clippingsDir: string,
  concurrency: number,
  aiClient: AIClient,
  options?: {
    skipLinks?: Set<string>;
    onSaved?: (link: string) => Promise<void>;
    translateBatch?: number;
    translateConcurrency?: number;
  }
): Promise<number> {
  await mkdir(clippingsDir, { recursive: true });
  const datePrefix = formatDateCompact();
  const used = new Set<string>();
  const skipLinks = options?.skipLinks || new Set<string>();
  const pending = articles.filter(article => !skipLinks.has(article.link));
  const tasks: Array<{ article: ScoredArticle; name: string }> = [];
  for (const article of pending) {
    const rawTitle = article.titleZh || article.title;
    const filenameTitle = await summarizeTitleForFilename(rawTitle, aiClient);
    const base = sanitizeFilename(filenameTitle);
    let name = `${datePrefix}-${base}.md`;
    for (let n = 2; used.has(name); n++) name = `${datePrefix}-${base}-${n}.md`;
    used.add(name);
    tasks.push({ article, name });
  }

  if (skipLinks.size > 0) {
    console.log(`[digest] Clippings resume: skip ${skipLinks.size}, remaining ${tasks.length}`);
  }

  let saved = skipLinks.size;
  // 文章级并发 × 篇内批次并发，总翻译请求控制在 translateConcurrency 内，避免 8×8 打满。
  const globalTranslate = options?.translateConcurrency ?? 8;
  const perArticleTranslate = Math.max(1, Math.floor(globalTranslate / Math.max(1, concurrency)));
  await runWithConcurrency(tasks.length, concurrency, async (index) => {
    const { article, name } = tasks[index]!;
    const raw = await fetchArticleMarkdown(article.link);
    if (!raw) {
      console.warn(`[digest] ✗ Clipping failed: ${article.title}`);
      return;
    }
    const bilingual = await addBilingualTranslation(raw, aiClient, {
      translateBatch: options?.translateBatch,
      translateConcurrency: perArticleTranslate,
    });
    await writeFile(`${clippingsDir}/${name}`, buildClippingMarkdown(article, bilingual), 'utf8');
    saved++;
    if (options?.onSaved) await options.onSaved(article.link);
    console.log(`[digest] ✓ Clipping saved: ${name}`);
  });
  return saved;
}
