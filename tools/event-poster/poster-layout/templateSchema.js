const fs = require('fs');
const path = require('path');
const cheerio = require('cheerio');


function extractSchema(templateName) {

  const templatePath = path.join(
    process.cwd(),
    'templates',
    templateName,
    'template.html'
  );

  const html = fs.readFileSync(templatePath, 'utf8');

  const $ = cheerio.load(html, {
    decodeEntities: false
  });

  const schema = {
    title: $('title').text(),
    fields: []
  };

  const addedKeys = new Set();

  function addField(field) {
    if (addedKeys.has(field.key))
      return;
    addedKeys.add(field.key);
    schema.fields.push(field);
  }

  /**
   * 1. ATTRIBUTES
   */
  $('[data-default]').each((_, el) => {

    const element = $(el);

    const defaultValue = element.attr('data-default');
    const options = element.attr('data-options')?.split('|');
    const upload = element.attr('data-upload') === 'true';

    // проверка на image select
    const isImageOption =
      options &&
      typeof defaultValue === 'string' &&
      /\.(png|jpe?g|webp)$/i.test(defaultValue);

    for (const attr in el.attribs) {
      const value = element.attr(attr);
      const match = value?.match(/{{(.*?)}}/);
      if (!match) continue;
      const key = match[1].trim();

      if (upload) {
        addField({
          type: 'image',
          key,
          default: defaultValue
        });
      } else if (isImageOption) {
        addField({
          type: 'select-image',
          key,
          options,
          default: defaultValue
        });
      } else if (options) {
        addField({
          type: 'select',
          key,
          options,
          default: defaultValue
        });
      } else {
        addField({
          type: 'text',
          key,
          default: defaultValue
        });
      }
    }
  });



  /**
   * 2. TEXT VALUES from comments
   */
  $('*').each((_, el) => {
    const htmlContent = $(el).contents()
      .filter((_, node) => node.type === 'text' || node.type === 'comment')
      .map((_, node) => $.html(node))
      .get()
      .join('');

    if (!htmlContent)
      return;

    const varMatch = htmlContent.match(
      /{{(.*?)}}/
    );

    if (!varMatch)
      return;

    const key = varMatch[1].trim();

    // ignore color
    if (key.endsWith('.color'))
      return;

    const commentMatch = htmlContent.match(/<!--\s*default:(.*?)\s*-->/);

    if (!commentMatch)
      return;

    addField({
      type: 'text',
      key,
      default: commentMatch[1]
    });
  });

  return schema;
}

module.exports = {
  extractSchema
};
