// Native boundary shared with the Playwright reporter. Preserve valid selectors
// even if an unrelated case title cannot be represented by --test-list.
import { assertContextMatches, checkStateCompleteness, formatPlaywrightTestListEntry, readStateFile } from "./state.mjs";

try {
  const [file, revision, target] = process.argv.slice(2);
  const state = readStateFile(file);
  assertContextMatches(state, { revision, target });
  if (!state.cases.length) throw new Error("No cases recorded");
  const { reasons, remainingFailed, remainingUnfinished } = checkStateCompleteness(state);
  const entries = {};
  const invalid = {};
  for (const item of state.cases) {
    try {
      entries[item.id] = formatPlaywrightTestListEntry(item);
    } catch (error) {
      entries[item.id] = null;
      invalid[item.id] = error.message;
    }
  }
  const groups = {
    failed: remainingFailed.map(item => item.id),
    unfinished: remainingUnfinished.map(item => item.id),
  };
  process.stdout.write(JSON.stringify({ entries, invalid, groups, errors: reasons, counts: state.counts }));
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}
