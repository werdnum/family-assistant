// Conventions that keep tool fixtures recognisably invented. This is a tripwire for pasted
// recordings, not an anonymiser: it cannot tell whether a name in free text is real.

const RESERVED_HOST = /(^|\.)example\.(com|org|net)$/;
const SYNTHETIC_UUID = /^00000000-0000-4000-8000-\d{12}$/;

// Fields that name a person, place, device or record have to say that they are examples.
const IDENTIFYING_KEYS = new Set([
  'author_name',
  'calendar_url',
  'destination_addresses',
  'destinations',
  'document_title',
  'entity_id',
  'event_id',
  'formatted_address',
  'name',
  'new_summary',
  'origin_addresses',
  'origins',
  'place_id',
  'summary',
  'title',
]);

const COORDINATE_KEYS = new Set(['lat', 'latitude', 'lng', 'lon', 'longitude']);

const TEXT_RULES = [
  [
    'URL outside the reserved example domains',
    /https?:\/\/[^\s"'<>)]+/gi,
    (url) => window.URL.canParse(url) && RESERVED_HOST.test(new window.URL(url).hostname),
  ],
  [
    'email outside the reserved example domains',
    /[\w.+-]+@([\w-]+(?:\.[\w-]+)+)/g,
    (_email, host) => RESERVED_HOST.test(host.toLowerCase()),
  ],
  [
    'UUID outside the synthetic range',
    /[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/gi,
    (uuid) => SYNTHETIC_UUID.test(uuid),
  ],
  ['date outside 2030', /(?<!\d)(\d{4})-\d{2}-\d{2}(?!\d)/g, (_date, year) => year === '2030'],
  [
    'long number',
    /(?<![\w-])\+?\d(?:[ ()-]?\d){6,}(?![\w-])/g,
    (number) => /^555-01\d{2}$/.test(number),
  ],
  ['precise coordinate', /-?\b\d{1,3}\.\d{4,}/g, () => false],
];

// Dates and synthetic IDs are digit runs too, so drop them once their own rules have seen them.
const withoutDatesAndUuids = (text) =>
  text
    .replace(/\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?/g, '')
    .replace(/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/gi, '');

const parseNested = (text) => {
  if (!/^\s*[[{]/.test(text)) {
    return undefined;
  }
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
};

const checkText = (text) =>
  TEXT_RULES.filter(([rule, pattern, isAllowed]) => {
    const subject =
      rule === 'long number' || rule === 'precise coordinate' ? withoutDatesAndUuids(text) : text;
    return [...subject.matchAll(pattern)].some((match) => !isAllowed(...match));
  }).map(([rule]) => rule);

const walk = (value, key, path, report) => {
  if (typeof value === 'string') {
    const nested = parseNested(value);
    if (nested !== undefined) {
      walk(nested, key, path, report);
      return;
    }
    if (IDENTIFYING_KEYS.has(key) && !/example/i.test(value)) {
      report(path, 'identifying field without an example marker');
    }
    checkText(value).forEach((rule) => report(path, rule));
  } else if (typeof value === 'number') {
    if (COORDINATE_KEYS.has(key) && value !== 0) {
      report(path, 'precise coordinate');
    }
    checkText(String(value)).forEach((rule) => report(path, rule));
  } else if (Array.isArray(value)) {
    value.forEach((item, index) => walk(item, key, `${path}[${index}]`, report));
  } else if (value !== null && typeof value === 'object') {
    Object.entries(value).forEach(([childKey, child]) =>
      walk(child, childKey, `${path}.${childKey}`, report)
    );
  }
};

/**
 * Lists where a set of tool test cases departs from the synthetic conventions.
 * Findings give the location and the rule, never the value, so a failing run does not print it.
 */
export const findNonSyntheticValues = (toolTestCases) => {
  const findings = [];
  Object.entries(toolTestCases).forEach(([toolName, cases]) => {
    cases.forEach(({ tool_call: call, tool_response: response, timestamp }, index) => {
      const base = `${toolName}[${index}]`;
      const report = (path, rule) => findings.push(`${path}: ${rule}`);
      if (![call.id, response.tool_call_id].every((id) => /^call_example_\d+$/.test(id))) {
        report(base, 'tool call ID outside the synthetic format');
      }
      walk(call.function.arguments, null, `${base}.arguments`, report);
      walk(response.content, null, `${base}.content`, report);
      walk(response.error_traceback, null, `${base}.error_traceback`, report);
      walk([timestamp, response.timestamp], null, `${base}.timestamps`, report);
    });
  });
  return findings;
};
