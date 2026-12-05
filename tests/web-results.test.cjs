// Requires Node.js and jsdom. Run with: node --test tests/web-results.test.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const { JSDOM } = require('jsdom');

const html = fs.readFileSync(path.join(__dirname, '../website/index.html'), 'utf8');
const legacy = {
    aws_hosted: true,
    message: 'Hosted on AWS (CLOUDFRONT)',
    cached: true,
    url: 'https://example.com/path',
    domain: 'example.com',
    timestamp: '2026-01-01T12:00:00Z'
};

async function submit(t, payload, ok = true) {
    const dom = new JSDOM(html, {
        runScripts: 'dangerously',
        beforeParse(window) {
            window.fetch = async (endpoint, request) => {
                assert.equal(endpoint, 'https://api.awsornot.com/scan');
                assert.equal(request.method, 'POST');
                assert.equal(JSON.parse(request.body).url, legacy.url);
                return { ok, json: async () => payload };
            };
            // HTTP errors are explicitly exercised; don't log the expected error.
            window.console.error = () => {};
        }
    });
    t.after(() => dom.window.close());
    const { document, Event } = dom.window;
    document.querySelector('#urlInput').value = legacy.url;
    document.querySelector('#urlForm').dispatchEvent(new Event('submit', { cancelable: true }));
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(document.querySelector('button').disabled, false);
    return document.querySelector('#result');
}

function content(result, selector) {
    return result.querySelector(selector)?.textContent;
}

test('keeps the legacy cached result and service detail', async t => {
    const result = await submit(t, legacy);
    assert.equal(content(result, '.result-headline'), legacy.message);
    assert.equal(content(result, '.scan-service'), 'CLOUDFRONT');
    assert.equal(result.querySelector('.result-explanation').hidden, true);
    assert.match(result.textContent, /Result from cache:/);
});

test('falls back for unknown or incomplete detection objects', async t => {
    for (const detection of [{ status: 'future', explanation: 'new' }, { status: 'aws_detected' }]) {
        const result = await submit(t, { ...legacy, detection });
        assert.equal(content(result, '.result-headline'), legacy.message);
    }
});

for (const [status, label, hosted] of [
    ['aws_detected', 'AWS detected', true],
    ['no_aws_signal', 'No AWS signal', false],
    ['indeterminate', 'Couldn’t determine', false]
]) {
    test('shows ' + status + ' and renders API values as text', async t => {
        const literal = '<b>DNS observation</b>';
        const result = await submit(t, {
            ...legacy,
            aws_hosted: hosted,
            url: literal,
            domain: literal,
            message: literal,
            detection: { status, explanation: literal }
        });
        assert.equal(content(result, '.result-headline'), label);
        for (const selector of ['.result-explanation', '.scan-url', '.scan-domain', '.scan-details']) {
            assert.equal(content(result, selector), literal);
        }
        assert.equal(result.querySelector('b'), null);
    });
}

test('stays in the error state for non-success HTTP responses', async t => {
    const result = await submit(t, {}, false);
    assert.ok(result.querySelector('.result-error'));
    assert.equal(result.querySelector('.result-neutral'), null);
});

test('keeps AWS Service in the expanded details for an enriched positive result', async t => {
    const result = await submit(t, {
        ...legacy,
        detection: { status: 'aws_detected', explanation: 'CloudFront detected; origin unknown.' }
    });
    assert.equal(content(result, '.scan-service'), 'CLOUDFRONT');
    const details = result.querySelector('button[data-bs-toggle="collapse"]');
    assert.equal(details.getAttribute('aria-expanded'), 'false');
    assert.ok(result.querySelector('#' + details.getAttribute('aria-controls')));
});

test('rejects malformed success payloads instead of showing a negative scan', async t => {
    for (const payload of [null, { message: 'Not a valid scan result' }]) {
        const result = await submit(t, payload);
        assert.ok(result.querySelector('.result-error'));
        assert.equal(result.querySelector('.result-neutral'), null);
    }
});
