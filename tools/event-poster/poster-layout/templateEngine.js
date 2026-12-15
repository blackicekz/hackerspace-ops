const fs = require('fs');
const path = require('path');
const cheerio = require('cheerio');

function interpolate(template, data) {
  return template.replace(/{{(.*?)}}/g, (_, key) => {
    const keys = key.trim().split('.');
    let value = keys.reduce((acc, k) => acc?.[k], data) ?? '';
    if (value === '-') return '';
    return value;
  });
}


/**
 * setDeep(obj, "texts.title.value", "Hello")
 */
function setDeep(obj, path, value) {

  const keys = path.split('.');
  let cur = obj;

  for (let i = 0; i < keys.length - 1; i++) {

    if (!cur[keys[i]])
      cur[keys[i]] = {};

    cur = cur[keys[i]];
  }

  cur[keys[keys.length - 1]] = value;
}


/**
 * Deep merge defaults + options
 */
function deepMerge(defaults, options) {

  if (!options)
    return structuredClone(defaults);

  const result = structuredClone(defaults);

  function merge(target, source) {
    for (const key in source) {
      const value = source[key];
      if (
        typeof value === 'object' &&
        value !== null &&
        !Array.isArray(value)
      ) {
        if (!target[key])
          target[key] = {};

        merge(target[key], value);
      } else {
        target[key] = value;
      }
    }
  }
  merge(result, options);
  return result;
}


/**
 * Extract defaults using Cheerio
 */
function extractDefaults(html) {
  const $ = cheerio.load(html, {
    xmlMode: false,
    decodeEntities: false,
    recognizeSelfClosing: true
  });

  const defaults = {
    texts: {}
  };

  /**
   * 1. data-default attributes
   */
  $('[data-default]').each((_, el) => {

    const element = $(el);

    const defaultValue = element.attr('data-default');

    // ищем {{key}} в attributes
    for (const attr of el.attribs ? Object.keys(el.attribs) : []) {

      const value = element.attr(attr);

      if (!value) continue;

      const match = value.match(/{{(.*?)}}/);

      if (!match) continue;

      const key = match[1].trim();

      setDeep(defaults, key, defaultValue);
    }
  });

  /**
   * 2. defaults from comments <!--default:value-->
   */
  $('*').each((_, el) => {

    const element = $(el);
    const htmlContent = element.contents()
      .filter((_, node) => node.type === 'text' || node.type === 'comment')
      .map((_, node) => $.html(node))
      .get()
      .join('');

    if (!htmlContent) return;

    const variableMatch = htmlContent.match(/{{(.*?)}}/);

    if (!variableMatch) return;

    const key = variableMatch[1].trim();

    const commentMatch = htmlContent.match(/<!--\s*default:(.*?)\s*-->/i);

    if (!commentMatch) return;

    const defaultValue = commentMatch[1];

    setDeep(defaults, key, defaultValue);
  });


  return defaults;
}

async function compileTemplate(options = {}) {
  if (!options.template)
    throw new Error('options.template required');

  const templatePath = path.join(
    process.cwd(),
    'templates',
    options.template,
    'template.html'
  );

  const html = fs.readFileSync(templatePath, 'utf8');
  const defaults = extractDefaults(html);
  const finalOptions = deepMerge(defaults, options);

  return interpolate(html, finalOptions);
}


module.exports = {
  compileTemplate,
  extractDefaults
};
