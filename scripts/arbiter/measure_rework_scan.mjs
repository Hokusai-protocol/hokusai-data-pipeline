// Replay the SDK's merge-time measurement for a pinned, already-completed corpus.
import { createHash } from "node:crypto";
import { createReadStream, createWriteStream, readFileSync, writeFileSync } from "node:fs";
import { once } from "node:events";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const [sdk, work] = process.argv.slice(2);
const module = join(sdk, "packages/scan/dist/corpus/pr-measure.js");
const { measureCorpusRepo } = await import(pathToFileURL(module));
const plan = JSON.parse(readFileSync(join(work, "manifest.json")));
const files = [
  "prs.jsonl",
  "features.jsonl.gz",
  "s2.jsonl.gz",
  "corrective.cr-0.2.0.jsonl.gz",
];

process.env.GIT_NO_LAZY_FETCH = "1";
const output = createWriteStream(join(work, "measured.jsonl"), { mode: 0o600 });
const inputs = {};
let prs = 0;
for (const { repo } of plan.repos) {
  const repoDir = join(work, "corpus", repo.replace("/", "__"));
  const hashes = {};
  for (const file of files) {
    const digest = createHash("sha256");
    for await (const chunk of createReadStream(join(repoDir, file))) digest.update(chunk);
    hashes[file] = digest.digest("hex");
  }
  inputs[repo] = hashes;
  for (const row of measureCorpusRepo({ repoDir, asOf: plan.as_of, horizons: plan.horizons_days })) {
    const {
      pr_number, merge_sha, primary, dependency_bot, bot, has_text, outcomes,
    } = row;
    const record = { repo, pr_number, merge_sha, primary, dependency_bot, bot, has_text, outcomes };
    if (!output.write(JSON.stringify(record) + "\n")) await once(output, "drain");
    prs++;
  }
}
const finished = once(output, "finish");
output.end();
await finished;
writeFileSync(join(work, "measurement.json"), JSON.stringify({ inputs, prs }), { mode: 0o600 });
