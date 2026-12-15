#!/usr/bin/env node

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const ROOT = __dirname;
const TEMPLATES_DIR = path.join(ROOT, 'templates');
const TMP_DIR = path.join(ROOT, 'tmp');
const { generatePoster } = require('../poster-layout');
const { extractSchema } = require('../poster-layout/templateSchema');

function usage(exitCode = 0) {
  const stream = exitCode ? process.stderr : process.stdout;
  stream.write(`Usage:
  node local-generate.js --list
  node local-generate.js --schema TEMPLATE
  node local-generate.js CONFIG.json [--output FILE.png]

CONFIG.json example:
{
  "template": "event-dd",
  "output": "poster.png",
  "Заголовок": "D&D",
  "Дата": "09/09/2026",
  "Фон": "/absolute/path/to/background.jpg"
}
`);
  process.exit(exitCode);
}

function argValue(flag) {
  const index = process.argv.indexOf(flag);
  return index >= 0 ? process.argv[index + 1] : undefined;
}

function listTemplates() {
  return fs.readdirSync(TEMPLATES_DIR, { withFileTypes: true })
    .filter((entry) => entry.isDirectory())
    .map((entry) => ({ id: entry.name, ...extractSchema(entry.name) }));
}

function escapeText(value) {
  if (typeof value !== 'string') return value;
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
    .replace(/\r\n?|\n/g, '<br/>');
}

function stageImage(sourcePath) {
  const absolute = path.resolve(sourcePath);
  if (!fs.statSync(absolute).isFile()) throw new Error(`Image is not a file: ${absolute}`);
  fs.mkdirSync(TMP_DIR, { recursive: true });
  const digest = crypto.createHash('sha256').update(absolute).digest('hex').slice(0, 12);
  const stagedName = `${digest}-${path.basename(absolute)}`;
  fs.copyFileSync(absolute, path.join(TMP_DIR, stagedName));
  return path.join('tmp', stagedName);
}

async function main() {
  process.chdir(ROOT);

  if (process.argv.includes('--help') || process.argv.includes('-h')) usage();
  if (process.argv.includes('--list')) {
    for (const template of listTemplates()) console.log(`${template.id}\t${template.title}`);
    return;
  }

  const schemaName = argValue('--schema');
  if (schemaName) {
    console.log(JSON.stringify(extractSchema(schemaName), null, 2));
    return;
  }

  const configArg = process.argv.slice(2).find((arg) => !arg.startsWith('-') && arg !== argValue('--output'));
  if (!configArg) usage(1);

  const configPath = path.resolve(configArg);
  const raw = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  if (!raw.template) throw new Error('Config must contain "template"');

  const schema = extractSchema(raw.template);
  const imageKeys = new Set(schema.fields.filter((field) => field.type === 'image').map((field) => field.key));
  const config = { ...raw };

  for (const [key, value] of Object.entries(config)) {
    if (key === 'template' || key === 'output' || key === 'width' || key === 'height') continue;
    config[key] = imageKeys.has(key) && path.isAbsolute(value) ? stageImage(value) : escapeText(value);
  }

  const outputOverride = argValue('--output');
  config.output = path.resolve(outputOverride || config.output || 'poster.png');
  await generatePoster(config);
  console.log(config.output);
}

main().catch((error) => {
  console.error(error.message);
  process.exit(1);
});
