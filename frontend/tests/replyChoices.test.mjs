import assert from "node:assert/strict";
import test from "node:test";
import { unified } from "unified";
import remarkParse from "remark-parse";
import { remarkReplyChoices } from "../src/lib/replyChoices.ts";

const processor = unified().use(remarkParse).use(remarkReplyChoices);
const parse = text => processor.runSync(processor.parse(text)).children.at(-1);

test("model-authored selectable answers retain their visible labels", () => {
  const options = parse("Silakan pilih salah satu:\n\n1. **3 tangki**\n2. 4 tangki");
  assert.equal(options.lang, "citya-choices");
  assert.equal(options.value, "3 tangki\n4 tangki");
});

test("informational lists stay lists", () => {
  assert.equal(parse("Kebutuhan data:\n\n- Jumlah tangki\n- Isi per tangki").type, "list");
});
