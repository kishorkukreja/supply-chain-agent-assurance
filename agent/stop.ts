// Ask the review that uses a state file to stop: node agent/stop.ts --state <path>
import { existsSync, writeFileSync } from "node:fs";
import { stopFilePath } from "./run_control.ts";

const [flag, statePath] = process.argv.slice(2);
if (flag !== "--state" || !statePath) {
  process.stderr.write("usage: node agent/stop.ts --state <path of the review's state file>\n");
  process.exit(2);
}
if (!existsSync(statePath)) {
  process.stderr.write(`no review state at ${statePath}; nothing was asked to stop\n`);
  process.exit(1);
}
writeFileSync(stopFilePath(statePath), "");
process.stdout.write(`asked the review using ${statePath} to stop\n`);
