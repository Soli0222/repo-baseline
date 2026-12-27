import { GitHub, Manifest, registerReleaseType, registerVersioningStrategy, setLogger } from 'release-please';
import { ChartVersionPlugin, forceStaleChartUpdates } from './chart-version.mjs';
import { ForkNode } from './fork-node.mjs';
import { ForkVersioningStrategy } from './fork-version.mjs';

registerVersioningStrategy('psr', () => new ForkVersioningStrategy());
registerReleaseType('psr-node', options => new ForkNode(options));

// Keep stdout limited to the JSON result so scripts/releases.py can parse it.
setLogger({
  trace: () => {},
  debug: () => {},
  info: () => {},
  warn: (...args) => console.warn(...args),
  error: (...args) => console.error(...args),
});

const [owner, repo, branch, mode] = process.argv.slice(2);
if (!owner || !repo || !branch || !['dry-run', 'apply'].includes(mode)) {
  throw new Error('Usage: prs.mjs owner repo branch dry-run|apply');
}
const github = await GitHub.create({
  owner, repo, defaultBranch: branch, token: process.env.GITHUB_TOKEN,
});
const manifest = await Manifest.fromManifest(github, branch);
const chartVersion = new ChartVersionPlugin(github, branch, manifest.repositoryConfig);
manifest.plugins.push(chartVersion);
forceStaleChartUpdates(manifest, chartVersion);
if (mode === 'apply') {
  const prs = await manifest.createPullRequests();
  console.log(JSON.stringify({
    repository: `${owner}/${repo}`,
    pullRequests: prs.filter(Boolean).map(pr => pr.number),
    charts: chartVersion.charts,
  }));
} else {
  const candidates = await manifest.buildPullRequests();
  console.log(JSON.stringify({
    repository: `${owner}/${repo}`,
    candidates: candidates.map(candidate => ({
      version: candidate.version?.toString(),
      branch: candidate.headRefName,
      title: candidate.title.toString(),
      files: candidate.updates.map(update => update.path),
    })),
    charts: chartVersion.charts,
  }));
}
