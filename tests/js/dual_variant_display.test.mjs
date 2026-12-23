import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const context = vm.createContext({
    console, URL,
    document: {
        getElementById: () => null,
        createElement: () => ({ style: {}, append() {}, appendChild() {} }),
        head: { appendChild() {} },
    },
    app: { registerExtension() {} },
});

const source = readFileSync(new URL("../../web/clip_bin_picker.js", import.meta.url), "utf8")
    .replace(/^import .*;\r?\n/gm, "")
    .replaceAll("import.meta.url", JSON.stringify("file:///clipstream/web/clip_bin_picker.js"));
vm.runInContext(source, context, { filename: "clip_bin_picker.js" });

function display(label, clip) {
    return vm.runInContext("dualVariantDisplay(label, clip)", Object.assign(context, { label, clip }));
}

const missingSecond = display("二采", {
    parent_clip_id: "clip_parent",
    variants: {
        "一采": { has_latent: true, duration_seconds: 4.2 },
        "二采": { has_latent: false },
    },
});
assert.equal(missingSecond.hasLatent, false);
assert.equal(missingSecond.name, "二采");
assert.equal(missingSecond.detail, "未归档");
assert.match(missingSecond.title, /未包含二采潜空间/);

const missingKey = display("二采", { variants: { "一采": { has_latent: true, duration_seconds: 4.2 } } });
assert.equal(missingKey.detail, "未归档", "an absent 二采 entry is reported too");

const first = display("一采", { variants: { "一采": { has_latent: true, duration_seconds: 4.2 } } });
assert.equal(first.name, "一采·原始");
assert.equal(first.detail, "4.20s");

const presentSecond = display("二采", {
    parent_clip_id: "clip_parent",
    variants: { "二采": { has_latent: true, duration_seconds: 3.28 } },
});
assert.equal(presentSecond.hasLatent, true);
assert.equal(presentSecond.name, "二采·裁切后");
assert.equal(presentSecond.detail, "3.28s");

console.log("Dual variant display: 8 assertions passed");