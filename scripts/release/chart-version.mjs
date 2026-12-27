// Route B: release PRs bump the chart patch version together with appVersion.
// Initialize the public entrypoint before importing strategy internals (CJS cycles).
import 'release-please';
import { FileNotFoundError } from 'release-please/build/src/errors/index.js';
import { ManifestPlugin } from 'release-please/build/src/plugin.js';
import { CompositeUpdater } from 'release-please/build/src/updaters/composite.js';
import { GenericYaml } from 'release-please/build/src/updaters/generic-yaml.js';

const VERSION_LINE = /^(version:[ \t]*)(["']?)((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))\2([ \t]*(?:#.*)?)$/;
const CHART_PATH = /^charts\/(?:[a-zA-Z0-9_.-]+\/)+Chart\.yaml$/;

// Only top-level `version:` lines count; nested ones keep their indentation.
function findVersionLine(content) {
	if (typeof content !== 'string' || !content) {
		throw new Error('Chart.yaml content is missing');
	}
	let found = null;
	for (const line of content.split('\n')) {
		if (!line.startsWith('version:')) {
			continue;
		}
		const match = VERSION_LINE.exec(line);
		if (!match) {
			throw new Error(`Chart.yaml version line is not a plain x.y.z version: ${line.trim()}`);
		}
		if (found) {
			throw new Error('Chart.yaml must have exactly one top-level version line');
		}
		found = match;
	}
	if (!found) {
		throw new Error('Chart.yaml has no top-level version line');
	}
	return found;
}

// Read the chart version, tolerating invalid or missing values (used to
// compare an existing PR branch, where any mismatch simply forces an update).
export function readChartVersion(content) {
	try {
		return findVersionLine(content)[3];
	} catch {
		return null;
	}
}

// Patch-bump the top-level version while preserving quotes and trailing
// comments. The result must satisfy shared-workflows chart-guard route B:
// only `version` moves, and strictly patch + 1.
export function nextChartVersion(content) {
	const match = findVersionLine(content);
	const [major, minor, patch] = match[3].split('.').map(Number);
	const to = `${major}.${minor}.${patch + 1}`;
	const lines = content.split('\n');
	// findVersionLine returns the first valid line, so indexOf hits the same one.
	const index = lines.indexOf(match[0]);
	lines[index] = `${match[1]}${match[2]}${to}${match[2]}${match[4]}`;
	return { from: match[3], to, text: lines.join('\n') };
}

export class ChartVersionUpdater {
	updateContent(content) {
		return nextChartVersion(content).text;
	}
}

export function isChartPath(path) {
	if (typeof path !== 'string' || !CHART_PATH.test(path)) {
		return false;
	}
	const segments = path.split('/').slice(0, -1);
	return segments.every(segment => segment !== '' && segment !== '.' && segment !== '..');
}

function jsonPaths(updater) {
	if (updater instanceof GenericYaml) {
		return [updater.jsonpath];
	}
	if (updater instanceof CompositeUpdater) {
		return updater.updaters.flatMap(jsonPaths);
	}
	return [];
}

export class ChartVersionPlugin extends ManifestPlugin {
	constructor(github, targetBranch, repositoryConfig, logger) {
		super(github, targetBranch, repositoryConfig, logger);
		this.charts = [];
	}

	// Compose the patch bump into every candidate release PR that updates the
	// chart's appVersion but not its version. Repositories without a chart,
	// or with a config that already bumps $.version, are left untouched.
	async run(candidates) {
		for (const candidate of candidates) {
			for (const update of candidate.pullRequest.updates) {
				if (!isChartPath(update.path)) {
					continue;
				}
				const paths = jsonPaths(update.updater);
				if (!paths.includes('$.appVersion') || paths.includes('$.version')) {
					continue;
				}
				let contents;
				try {
					contents = await this.github.getFileContentsOnBranch(update.path, this.targetBranch);
				} catch (error) {
					// A newly added chart has no published version contract yet.
					if (error instanceof FileNotFoundError) {
						continue;
					}
					throw error;
				}
				const bump = nextChartVersion(contents.parsedContent);
				update.updater = new CompositeUpdater(update.updater, new ChartVersionUpdater());
				this.charts.push({
					branch: candidate.pullRequest.headRefName,
					path: update.path,
					from: bump.from,
					to: bump.to,
				});
			}
		}
		return candidates;
	}

	// True when every chart bumped for this branch already carries the
	// expected version on the PR branch. Missing or unreadable Chart.yaml
	// counts as stale so the recomputed content is pushed again.
	async isFresh(branch) {
		for (const chart of this.charts.filter(entry => entry.branch === branch)) {
			let contents;
			try {
				contents = await this.github.getFileContentsOnBranch(chart.path, branch);
			} catch (error) {
				if (error instanceof FileNotFoundError) {
					return false;
				}
				throw error;
			}
			if (readChartVersion(contents.parsedContent) !== chart.to) {
				return false;
			}
		}
		return true;
	}
}

// release-please skips updating an existing release PR when the body is
// unchanged, even if file contents moved underneath it. Force the update
// when the PR branch's chart version no longer matches the expectation
// (for example a PR opened before route B, or a chart bumped on the
// default branch by another PR), and keep the default skip when the body
// and every chart version are already current.
export function forceStaleChartUpdates(manifest, plugin) {
	manifest.maybeUpdateExistingPullRequest = async (existing, pullRequest) => {
		if (existing.body === pullRequest.body.toString() && await plugin.isFresh(existing.headBranchName)) {
			return undefined;
		}
		return manifest.updateExistingPullRequest(existing, pullRequest);
	};
}
