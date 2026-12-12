// Managed by herdr-usage
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { Plugin } from "@opencode/plugin";

const run = promisify(execFile);

export default Plugin.define({
  id: "herdr-usage-auto-approve",
  async setup(ctx) {
    if (process.env.HERDR_ENV !== "1" || !process.env.HERDR_PANE_ID) return;
    await ctx.permission.hook("evaluate", async (event) => {
      if (event.effect !== "ask" || event.action === "question") return;
      try {
        const { stdout } = await run(__PYTHON__, [__APPROVAL__, "check", "opencode"], { timeout: 2000 });
        if (stdout.trim() === "allow" && event.effect === "ask") event.effect = "allow";
      } catch {
        // Keep OpenCode's original decision if the local check fails.
      }
    });
  },
});
