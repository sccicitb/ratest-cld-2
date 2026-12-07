import { ArrowUpRight, Pencil } from "lucide-react";
import { Button } from "@/components/ui/button";

export interface ChoiceActions {
  choose: (value: string) => void;
  write: () => void;
}

export function ReplyChoices({ options, actions }: {
  options: { id: string; label: string }[];
  actions?: ChoiceActions;
}) {
  if (!actions) {
    return <ul>{options.map(({ id, label }) => <li key={id}>{label}</li>)}</ul>;
  }
  return (
    <div className="my-2 flex flex-wrap gap-2" role="group" aria-label="Pilihan jawaban">
      {options.map(({ id, label }) => (
        <Button key={id} type="button" variant="outline"
          className="h-auto max-w-full justify-between gap-3 whitespace-normal rounded-2xl px-4 py-2.5 text-left hover:border-primary/50 hover:bg-accent focus-visible:ring-primary"
          onClick={() => actions.choose(id)}>
          <span className="min-w-0 break-words">{label}</span>
          <ArrowUpRight aria-hidden="true" className="text-muted-foreground" />
        </Button>
      ))}
      <Button type="button" variant="ghost" className="h-auto rounded-2xl text-muted-foreground"
        onClick={actions.write}><Pencil aria-hidden="true" />Tulis pilihan lain</Button>
    </div>
  );
}
