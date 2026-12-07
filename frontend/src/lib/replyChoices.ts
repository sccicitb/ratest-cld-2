import type { Root, PhrasingContent } from "mdast";

function plainText(nodes: PhrasingContent[]): string {
  return nodes.map(node => {
    if ("children" in node) return plainText(node.children);
    if ("value" in node) return node.value;
    return "";
  }).join("");
}

/** Older replies and some models introduce a normal list with an explicit invitation. */
export function remarkReplyChoices() {
  return (tree: Root) => {
    tree.children.forEach((node, index) => {
      const intro = tree.children[index - 1];
      if (node.type !== "list" || intro?.type !== "paragraph") return;
      const cue = plainText(intro.children).trim();
      if (!/(?:\b(?:silakan|silahkan|coba) pilih\b|\bpilih(?:lah)? (?:salah satu|opsi|acuan)\b|\b(?:pilihan|opsi) (?:jawaban|yang tersedia)\s*[:?]$)/i.test(cue)) return;
      const labels = node.children.map(item => {
        const [paragraph] = item.children;
        return item.children.length === 1 && paragraph.type === "paragraph"
          ? plainText(paragraph.children).trim() : "";
      });
      if (labels.every(Boolean) && labels.length) {
        tree.children[index] = { type: "code", lang: "citya-choices", value: labels.join("\n") };
      }
    });
  };
}
