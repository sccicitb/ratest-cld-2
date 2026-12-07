import ReactMarkdown from "react-markdown";
import { ReplyChoices, type ChoiceActions } from "./ReplyChoices";
import { remarkReplyChoices } from "@/lib/replyChoices";
import remarkGfm from "remark-gfm";

/** Shared renderer keeps streamed and saved replies visually consistent. */
export function ChatMarkdown({ children, choices }: { children: string; choices?: ChoiceActions }) {
  return (
    <div className="prose-chat min-w-0 max-w-full">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkReplyChoices]}
        components={{
          pre: ({ node, children, ...props }) => {
            const code = node?.children[0];
            if (code?.type === "element" && code.tagName === "code"
              && Array.isArray(code.properties.className)
              && code.properties.className.includes("language-citya-choices")) {
              const value = code.children[0];
              if (value?.type === "text") {
                const lines = [...new Set(value.value.trim().split("\n").map(s => s.trim()).filter(Boolean))];
                return <ReplyChoices options={lines.map(label => ({ id: label, label }))} actions={choices} />;
              }
            }
            return <pre {...props}>{children}</pre>;
          },
          table: ({ children }) => (
            <div className="chat-table-scroll" role="region" aria-label="Tabel hasil chat" tabIndex={0}>
              <table>{children}</table>
            </div>
          ),
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
