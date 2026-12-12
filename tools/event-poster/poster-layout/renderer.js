const puppeteer = require('puppeteer-core');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

async function renderPoster(html, options) {
  const outputPath = options.output || 'poster.png';
  const templateDir = path.join(process.cwd(), 'templates', options.template);
  const templateBase = pathToFileURL(templateDir + path.sep).href;
  const workDir = await fs.mkdtemp(path.join(os.tmpdir(), 'blackice-render-'));
  try {
    const documentPath = path.join(workDir, 'poster.html');
    const document = html.replace(/<head>/i, `<head><base href="${templateBase}">`);
    await fs.writeFile(documentPath, document, 'utf8');
    const browser = await puppeteer.launch({
      headless: true,
      executablePath: process.env.PUPPETEER_EXECUTABLE_PATH,
      args: ['--no-sandbox'],
    });
    try {
      const page = await browser.newPage();
      await page.goto(pathToFileURL(documentPath).href, { waitUntil: 'networkidle0' });
      await page.evaluate(() => window.document.fonts.ready);
      const size = await page.evaluate(() => {
        const { width, height } = window.document.body.dataset;
        return { width: Number(width) || 1080, height: Number(height) || 1920 };
      });
      await page.setViewport({
        width: options.width || size.width,
        height: options.height || size.height,
        deviceScaleFactor: 2,
      });
      await page.screenshot({ path: outputPath, type: 'png' });
    } finally {
      await browser.close();
    }
  } finally {
    await fs.rm(workDir, { recursive: true, force: true });
  }
}

module.exports = { renderPoster };
