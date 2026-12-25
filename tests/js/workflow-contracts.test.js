//
// tests/js/workflow-contracts.test.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Contracts of the GitHub workflows that actionlint does not check.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.resolve(__dirname, '../..');
const read = (...parts) => fs.readFileSync(path.join(ROOT, ...parts), 'utf8');
const workflows = fs.readdirSync(path.join(ROOT, '.github/workflows'))
    .map((name) => [name, read('.github/workflows', name)]);

const groups = [...read('.github/workflows/ci.yml').matchAll(/^ {12}grep: '(.+)'$/gm)]
    .map((match) => new RegExp(match[1]));
// Tags sit at the end of a test or describe title.
const titles = fs.readdirSync(path.join(ROOT, 'tests/e2e'))
    .filter((name) => name.endsWith('.spec.mjs'))
    .flatMap((name) => [...read('tests/e2e', name).matchAll(/["'`][^"'`\n]*?((?: @[a-z0-9-]+)+)["'`]/g)])
    .map((match) => match[1].trim().split(' '));
// These only modify a run; they do not name a group.
const MODIFIERS = new Set(['@slow', '@theme-matrix', '@viewport-matrix']);
const tags = [...new Set(titles.flat())].filter((tag) => !MODIFIERS.has(tag));

test('every spec tag is selected by a browser group and no group is empty', () => {
    assert.ok(groups.length > 0 && tags.length > 0);
    assert.deepEqual(tags.filter((tag) => !groups.some((group) => group.test(tag))), []);
    for (const group of groups) assert.ok(tags.some((tag) => group.test(tag)), `empty group ${group}`);
});

test('actions are pinned to a commit and no step may fail silently', () => {
    for (const [name, text] of workflows) {
        for (const [, ref] of text.matchAll(/^\s*(?:- )?uses:\s*([^\s#]+)/gm)) {
            if (!ref.startsWith('./')) assert.match(ref, /@[0-9a-f]{40}$/, `${name}: ${ref}`);
        }
        assert.doesNotMatch(text, /continue-on-error/, name);
    }
});

test('docs dependency scan recognizes the frozen input and retains package coverage proof', () => {
    const docs = read('.github/workflows/docs-build.yml');
    const frozen = docs.match(/pip freeze --all > (\S+)/)?.[1];
    assert.ok(frozen, 'the scan must use all installed package versions');
    const scan = docs.match(/      - name: Trivy scan docs dependencies\n([\s\S]*?)(?=\n      - name:)/)?.[1];
    assert.ok(scan, 'docs dependency scan step is required');
    const [, analyzer, pattern] = scan.match(/^ {10}TRIVY_FILE_PATTERNS: '([^:]+):([^']+)'$/m) || [];
    assert.equal(analyzer, 'pip');
    const filePattern = new RegExp(pattern);
    assert.match(frozen, filePattern);
    assert.match(`scan/${frozen}`, filePattern);
    assert.doesNotMatch(`other-${frozen}`, filePattern);
    assert.doesNotMatch(frozen.replace('.txt', 'Xtxt'), filePattern);
    assert.doesNotMatch(`${frozen}.bak`, filePattern);
    assert.equal(scan.match(/^ {10}scan-ref: '([^']+)'$/m)?.[1], frozen);
    assert.match(scan, /^ {10}list-all-pkgs: true$/m);
    assert.match(scan, /^ {10}TRIVY_IGNOREFILE: \/dev\/null$/m);
    assert.equal(docs.match(/--expect-class lang-pkgs --expect-target (\S+)/)?.[1], frozen);
    assert.match(docs, /--ignorefile \.trivyignore --fail-on-findings/);
});
