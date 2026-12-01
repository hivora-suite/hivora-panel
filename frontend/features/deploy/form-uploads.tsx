"use client";

import { FileArchive, Trash2, Upload } from "lucide-react";
import { useRef, useState, type DragEvent } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { upload, type Schemas } from "@/lib/api/client";
import { useI18n, type Localized, type MessageKey } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import type { Values } from "./generated-form";

/** What a template's form takes before the first start (game.uploads). */
export type UploadDef = { when: Record<string, string>; label: Localized; volume: string; path: string; accept: string[]; loader: string | null };
type Staged = Schemas["StagedOut"];
export type FormFile = { id: number; name: string; size: number; progress: number; staged?: Staged; error?: string };

const LOADERS = new Set(["fabric", "quilt", "forge", "neoforge", "plugin"]);

/** The upload the form offers now: the first whose `when` matches its values. */
export const matchingUpload = (defs: UploadDef[] | undefined, values: Values) =>
  (defs ?? []).find((u) => Object.entries(u.when).every(([k, v]) => String(values[k]) === v));

/** Changes when another upload is offered (e.g. another server type): its files start over. */
export const uploadKey = (def: UploadDef | undefined) => (def ? `${def.volume}/${def.path}/${def.loader}` : "");

/** A .jar made for another loader than the server's: refused by the deploy. */
export const wrongLoader = (def: UploadDef, f: FormFile) =>
  Boolean(def.loader && f.staged?.loader && LOADERS.has(f.staged.loader) && f.staged.loader !== def.loader);

/** Ready to deploy: every file sent, none refused. */
export const filesReady = (def: UploadDef | undefined, files: FormFile[]) =>
  !def || files.every((f) => f.staged && !f.error && !wrongLoader(def, f));

/** Files sent with the form (e.g. a modded server's mods): each one uploaded at once and
 *  kept by Hivora, then placed in the app's volume by the deploy, before the first start. */
export function FormUploads({ def, files, setFiles }: {
  def: UploadDef;
  files: FormFile[];
  setFiles: (update: (files: FormFile[]) => FormFile[]) => void;
}) {
  const { t, l, lang, errorMessage } = useI18n();
  const picker = useRef<HTMLInputElement>(null);
  const [over, setOver] = useState(false);
  const nextId = useRef(0);

  const patch = (id: number, change: Partial<FormFile>) => setFiles((fs) => fs.map((f) => (f.id === id ? { ...f, ...change } : f)));
  const add = (list: FileList | null) => {
    for (const file of [...(list ?? [])]) {
      const accepted = def.accept.some((ext) => file.name.toLowerCase().endsWith(ext));
      const id = nextId.current++;
      setFiles((fs) => [
        ...fs.filter((f) => f.name !== file.name), // the same name again: replaces it
        { id, name: file.name, size: file.size, progress: 0, error: accepted ? undefined : t("deploy.uploads.notAccepted", { accept: def.accept.join(", ") }) },
      ]);
      if (!accepted) continue;
      upload<Staged>("/apps/uploads", file, { query: { name: file.name }, onProgress: (progress) => patch(id, { progress }) })
        .then((staged) => patch(id, { staged, progress: 1 }))
        .catch((e) => patch(id, { error: errorMessage(e) }));
    }
  };
  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setOver(false);
    add(e.dataTransfer.files);
  };
  const size = (n: number) => new Intl.NumberFormat(lang, { style: "unit", unit: n >= 1024 ** 2 ? "megabyte" : "kilobyte", unitDisplay: "short", maximumFractionDigits: 1 }).format(n >= 1024 ** 2 ? n / 1024 ** 2 : n / 1024);

  return (
    <section className="surface grid gap-3 rounded-lg border p-4">
      <div className="grid gap-0.5">
        <h3 className="flex items-center gap-2 text-sm font-medium">
          <FileArchive className="size-4" /> {l(def.label)}
        </h3>
        <p className="text-xs text-muted-foreground">{t("deploy.uploads.help", { path: `${def.volume}/${def.path}` })}</p>
      </div>
      <button
        type="button"
        onClick={() => picker.current?.click()}
        onDragOver={(e) => {
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={onDrop}
        className={cn(
          "grid place-items-center gap-1 rounded-lg border-2 border-dashed px-4 py-6 text-sm text-muted-foreground transition-colors hover:border-primary hover:bg-primary/5",
          over && "border-primary bg-primary/5",
        )}
      >
        <Upload className="size-5" />
        <span className="font-medium text-foreground">{t("deploy.uploads.choose")}</span>
        <span className="text-xs">{t("deploy.uploads.drop", { accept: def.accept.join(", ") })}</span>
      </button>
      <input
        ref={picker}
        type="file"
        multiple
        accept={def.accept.join(",")}
        className="sr-only"
        aria-label={t("deploy.uploads.choose")}
        onChange={(e) => {
          add(e.target.files);
          e.target.value = "";
        }}
      />
      {files.length > 0 && (
        <ul className="divide-y rounded-lg border">
          {files.map((f) => {
            const wrong = wrongLoader(def, f);
            return (
              <li key={f.id} className="grid gap-1 px-3 py-2">
                <div className="flex items-center gap-2">
                  <span className="min-w-0 flex-1 truncate font-mono text-sm">{f.name}</span>
                  {f.staged?.loader && (
                    <Badge className={cn(wrong ? "bg-danger/15 text-danger" : "bg-muted text-foreground")}>
                      {t(`files.loader.${f.staged.loader}` as MessageKey)}
                    </Badge>
                  )}
                  <span className="text-xs text-muted-foreground tabular-nums">{size(f.size)}</span>
                  <Button size="sm" variant="ghost" aria-label={t("files.delete", { name: f.name })} title={t("files.delete", { name: f.name })} onClick={() => setFiles((fs) => fs.filter((x) => x.id !== f.id))}>
                    <Trash2 className="text-danger" />
                  </Button>
                </div>
                {!f.staged && !f.error && (
                  <div className="h-1.5 overflow-hidden rounded-full bg-muted" role="progressbar" aria-valuenow={Math.round(f.progress * 100)}>
                    <div className="h-full bg-primary transition-[width]" style={{ width: `${Math.round(f.progress * 100)}%` }} />
                  </div>
                )}
                {(f.error || wrong) && (
                  <span className="text-xs text-danger">
                    {f.error ?? t("deploy.uploads.wrongLoader", { loader: t(`files.loader.${f.staged!.loader}` as MessageKey), expected: t(`files.loader.${def.loader}` as MessageKey) })}
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
