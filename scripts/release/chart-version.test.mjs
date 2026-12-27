import assert from 'node:assert/strict';
import { test } from 'node:test';
import yaml from 'js-yaml';
// Initialize the public entrypoint before importing strategy internals (CJS cycles).
import 'release-please';
import { FileNotFoundError } from 'release-please/build/src/errors/index.js';
import { CompositeUpdater } from 'release-please/build/src/updaters/composite.js';
import { GenericYaml } from 'release-please/build/src/updaters/generic-yaml.js';
import { Version } from 'release-please/build/src/version.js';
import { TagName } from 'release-please/build/src/util/tag-name.js';
import { parseConventionalCommits } from 'release-please/build/src/commit.js';
import {
	ChartVersionPlugin,
	ChartVersionUpdater,
	forceStaleChartUpdates,
	isChartPath,
	nextChartVersion,
	readChartVersion,
} from './chart-version.mjs';
import { ForkNode } from './fork-node.mjs';
import { ForkVersioningStrategy } from './fork-version.mjs';

const CHART = 'charts/app/Chart.yaml';
const BRANCH = 'release-please--branches--main';

const chartFile = versionLine => `apiVersion: v2
name: app
description: >-
  A folded description
  kept across lines.
${versionLine}
appVersion: 1.0.0
`;

const fakeGithub = files => ({
	async getFileContentsOnBranch(path, branch) {
		if (!files[path]?.[branch]) {
			throw new FileNotFoundError(`${path}@${branch}`);
		}
		return { parsedContent: files[path][branch] };
	},
});

const candidate = (updates, branch = BRANCH) => ({
	path: '.',
	pullRequest: { headRefName: branch, updates },
	config: {},
});

const appVersionUpdate = (version, path = CHART) => ({
	path,
	createIfMissing: false,
	updater: new GenericYaml('$.appVersion', Version.parse(version)),
});

const plugin = github => new ChartVersionPlugin(github, 'main', {});

// The same value-based comparison shared-workflows chart-guard applies to
// route B: only `version` and `appVersion` may change, strictly patch + 1.
function assertRouteB(before, after) {
	const changed = [...new Set([...Object.keys(before), ...Object.keys(after)])]
		.filter(key => before[key] !== after[key]);
	assert.deepEqual(changed.sort(), ['appVersion', 'version']);
	const [major, minor, patch] = String(before.version).split('.').map(Number);
	assert.equal(after.version, `${major}.${minor}.${patch + 1}`);
}

test('nextChartVersion patch-bumps the only top-level version line and preserves other bytes', () => {
	for (const [line, bumped, from, to] of [
		['version: 0.4.0', 'version: 0.4.1', '0.4.0', '0.4.1'],
		['version: "0.4.0" # keep', 'version: "0.4.1" # keep', '0.4.0', '0.4.1'],
		["version: '0.4.0'", "version: '0.4.1'", '0.4.0', '0.4.1'],
		['version: 1.2.3', 'version: 1.2.4', '1.2.3', '1.2.4'],
	]) {
		const text = chartFile(line);
		const result = nextChartVersion(text);
		assert.equal(result.text, text.replace(line, bumped));
		assert.equal(result.from, from);
		assert.equal(result.to, to);
		assert.ok(result.text.includes('A folded description\n  kept across lines.'));
	}
});

test('nextChartVersion rejects missing, duplicate and non-plain version lines', () => {
	for (const invalid of [
		chartFile('appVersion: 1.0.0'), // no version line at all
		`apiVersion: v2\nname: app\nversion: 0.4.0\nversion: 0.4.1\nappVersion: 1.0.0\n`,
		chartFile('version: v0.4.0'),
		chartFile('version: 0.4.0-rc.1'),
		chartFile('version: 01.4.0'),
		chartFile('version: "0.4.0'), // unterminated quote
	]) {
		assert.throws(() => nextChartVersion(invalid), /version/);
	}
	assert.equal(readChartVersion(chartFile('version: 0.4.0')), '0.4.0');
	assert.equal(readChartVersion(chartFile('version: v0.4.0')), null);
	assert.equal(readChartVersion(undefined), null);
});

test('isChartPath accepts managed chart directories and rejects other paths', () => {
	assert.ok(isChartPath('charts/summaly/Chart.yaml'));
	assert.ok(isChartPath('charts/deploy/sample/Chart.yaml'));
	for (const path of ['Chart.yaml', 'charts/Chart.yaml', 'charts/../Chart.yaml', 'deploy/Chart.yaml', 'charts/app/values.yaml']) {
		assert.ok(!isChartPath(path), path);
	}
});

test('the plugin composes a patch bump after the appVersion update and passes route B', async () => {
	for (const [versionLine, from, to] of [
		['version: 0.4.0', '0.4.0', '0.4.1'],
		['version: "0.4.0" # keep', '0.4.0', '0.4.1'],
		["version: '0.4.0'", '0.4.0', '0.4.1'],
		['version: 0.4.1', '0.4.1', '0.4.2'],
	]) {
		const before = chartFile(versionLine);
		const github = fakeGithub({ [CHART]: { main: before } });
		const chartVersion = plugin(github);
		const [composed] = (await chartVersion.run([candidate([appVersionUpdate('1.2.3')])]))
			.flatMap(entry => entry.pullRequest.updates.filter(update => update.path === CHART));
		assert.ok(composed.updater instanceof CompositeUpdater);
		assert.deepEqual(chartVersion.charts, [{ branch: BRANCH, path: CHART, from, to }]);
		const after = composed.updater.updateContent(before);
		assert.equal(yaml.load(after).version, to);
		assert.equal(yaml.load(after).appVersion, '1.2.3');
		assertRouteB(yaml.load(before), yaml.load(after));
	}
});

test('repositories without a chart are untouched no-ops', async () => {
	const github = fakeGithub({});
	const chartVersion = plugin(github);
	const updates = [
		{ path: 'package.json', createIfMissing: false, updater: { updateContent: text => text } },
		{ path: 'charts/README.md', createIfMissing: false, updater: { updateContent: text => text } },
	];
	const [result] = await chartVersion.run([candidate(updates)]);
	assert.equal(result.pullRequest.updates[0].updater.updateContent('x'), 'x');
	assert.deepEqual(chartVersion.charts, []);
});

test('configs that already bump the chart version are not double-bumped', async () => {
	const before = chartFile('version: 0.4.0');
	const github = fakeGithub({ [CHART]: { main: before } });
	const chartVersion = plugin(github);
	const alreadyBumping = {
		path: CHART,
		createIfMissing: false,
		updater: new CompositeUpdater(
			new GenericYaml('$.appVersion', Version.parse('1.2.3')),
			new GenericYaml('$.version', Version.parse('9.9.9')),
		),
	};
	const [result] = await chartVersion.run([candidate([alreadyBumping])]);
	assert.equal(result.pullRequest.updates[0].updater, alreadyBumping.updater);
	assert.deepEqual(chartVersion.charts, []);
	const after = result.pullRequest.updates[0].updater.updateContent(before);
	assert.equal(yaml.load(after).version, '9.9.9');
});

test('summaly psr-node release composes the chart patch bump (0.4.1 -> 0.4.2)', async () => {
	const packageContent = JSON.stringify({ name: 'summaly', version: '6.0.0-psr.4.9' });
	const before = chartFile('version: 0.4.1').replace('appVersion: 1.0.0', 'appVersion: 6.0.0-psr.4.9');
	const github = {
		repository: { owner: 'Soli0222', repo: 'summaly', defaultBranch: 'master' },
		async getFileContentsOnBranch(path) {
			return { parsedContent: path === 'package.json' ? packageContent : before };
		},
	};
	const node = new ForkNode({
		github,
		targetBranch: 'master',
		includeComponentInTag: false,
		includeVInTag: false,
		versioningStrategy: new ForkVersioningStrategy(),
		extraFiles: [{ type: 'yaml', path: 'charts/summaly/Chart.yaml', jsonpath: '$.appVersion' }],
	});
	const commits = parseConventionalCommits([{
		sha: 'b'.repeat(40), message: 'feat!: merge upstream Summaly 6.0.0', files: ['Dockerfile'],
	}]);
	const pr = await node.buildReleasePullRequest(commits, {
		tag: TagName.parse('6.0.0-psr.4.9'), sha: 'a'.repeat(40), notes: '',
	});
	assert.equal(pr.version.toString(), '6.0.0-psr.5.0.0');
	const chartVersion = new ChartVersionPlugin(github, 'master', {});
	const [result] = await chartVersion.run([candidate([pr.updates.find(update => update.path === 'charts/summaly/Chart.yaml')], pr.headRefName)]);
	assert.deepEqual(chartVersion.charts, [{
		branch: pr.headRefName, path: 'charts/summaly/Chart.yaml', from: '0.4.1', to: '0.4.2',
	}]);
	const composed = result.pullRequest.updates[0];
	const after = composed.updater.updateContent(before);
	assert.equal(yaml.load(after).appVersion, '6.0.0-psr.5.0.0');
	assert.equal(yaml.load(after).version, '0.4.2');
	assertRouteB(yaml.load(before), yaml.load(after));
});

test('stale chart versions on an existing release PR force an update, fresh ones do not', async () => {
	const base = chartFile('version: 0.4.0');
	const staleBranch = chartFile('version: 0.4.0'); // PR opened before route B: version never bumped
	const freshBranch = chartFile('version: 0.4.1');
	const github = fakeGithub({ [CHART]: { main: base } });
	const chartVersion = plugin(github);
	await chartVersion.run([candidate([appVersionUpdate('1.2.3')])]);
	assert.equal(await chartVersion.isFresh('unknown-branch'), true);
	assert.equal(await chartVersion.isFresh(BRANCH), false);

	const existing = { number: 42, headBranchName: BRANCH, body: 'notes' };
	const pullRequest = { body: { toString: () => 'notes' } };
	for (const [branchContent, forced] of [[staleBranch, true], [freshBranch, false]]) {
		github.getFileContentsOnBranch = async (path, ref) => {
			assert.equal(ref, BRANCH);
			return { parsedContent: branchContent };
		};
		let updated = 0;
		const manifest = { updateExistingPullRequest: async () => { updated += 1; return 'updated'; } };
		forceStaleChartUpdates(manifest, chartVersion);
		assert.equal(await manifest.maybeUpdateExistingPullRequest(existing, pullRequest), forced ? 'updated' : undefined);
		assert.equal(updated, forced ? 1 : 0);
	}

	// A changed body updates through the default path regardless of chart freshness.
	github.getFileContentsOnBranch = async () => ({ parsedContent: freshBranch });
	const manifest = { updateExistingPullRequest: async () => 'updated' };
	forceStaleChartUpdates(manifest, chartVersion);
	assert.equal(await manifest.maybeUpdateExistingPullRequest(existing, pullRequest), undefined);
	assert.equal(
		await manifest.maybeUpdateExistingPullRequest(existing, { body: { toString: () => 'new notes' } }),
		'updated',
	);

	// A missing Chart.yaml on the PR branch also counts as stale.
	const missing = fakeGithub({ [CHART]: { main: base } });
	const missingVersion = plugin(missing);
	await missingVersion.run([candidate([appVersionUpdate('1.2.3')])]);
	assert.equal(await missingVersion.isFresh(BRANCH), false);
});

test('ChartVersionUpdater is reusable and bumps from the content it receives', () => {
	const updater = new ChartVersionUpdater();
	assert.equal(updater.updateContent(chartFile('version: 0.4.0')).includes('version: 0.4.1'), true);
	assert.equal(updater.updateContent(chartFile('version: 1.9.9')).includes('version: 1.9.10'), true);
});
