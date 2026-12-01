"use client";

import { useMutation, useQuery } from "@tanstack/react-query";
import {
  ChevronRight,
  CornerLeftUp,
  Download,
  File as FileIcon,
  FilePlus,
  Folder,
  FolderPlus,
  HardDrive,
  Link2,
  Pencil,
  RefreshCw,
  RotateCw,
  Trash2,
  Upload,
} from "lucide-react";
import { useRef, useState, type DragEvent } from "react";

import { Alert } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { units } from "@/features/activity/host-charts";
import { FileEditor } from "@/features/sites/file-editor";
import { ApiError, api, upload, type AppDetail, type AppFileEntry, type AppFolder, type JobRef } from "@/lib/api/client";
import { keys, useAppAction } from "@/lib/api/hooks";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";

const join = (dir: string, name: string) => (dir ? `${dir}/${name}` : name);
const LOADER_FAMILY: Record<string, string> = { fabric: "fabric", quilt: "fabric", forge: "forge", neoforge: "neoforge" };

/** An app's files (its volumes under /srv/hivora/<app>): browse, edit, upload, rename,
 *  delete, download. Every change is a job; the list reads again when it ends. */
export function FilesPanel({ app, running, onJob }: { app: AppDetail; running: boolean; onJob: (jobId: number) => void }) {
  const { t, lang, errorMessage } = useI18n();
  const [dir, setDir] = useState("");
  const [open, setOpen] = useState<{ path: string; exists: boolean } | null>(null);
  const [changed, setChanged] = useState(false); // something changed: a restart applies it
  const [sending, setSending] = useState<{ name: string; index: number; count: number; progress: number } | null>(null);
  const [over, setOver] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const base = `/apps/${app.id}/files`;
  const u = units(lang);

  const folder = useQuery({
    queryKey: [...keys.files(app.id), dir],
    queryFn: () => api<AppFolder>(base, { query: { path: dir } }),
  });
  const queued = (job: JobRef) => {
    setChanged(true);
    onJob(job.id);
  };
  const act = useMutation({
    mutationFn: (req: () => Promise<JobRef>) => req(),
    onSuccess: queued,
  });
  const restart = useAppAction();
  const sendFiles = useMutation({
    mutationFn: async (files: File[]) => {
      for (const [index, file] of files.entries()) {
        setSending({ name: file.name, index: index + 1, count: files.length, progress: 0 });
        const send = (overwrite: boolean) =>
          upload<JobRef>(`${base}/upload`, file, {
            query: { folder: dir, name: file.name, overwrite: String(overwrite) },
            onProgress: (progress) => setSending((s) => s && { ...s, progress }),
          });
        try {
          queued(await send(false));
        } catch (e) {
          if (!(e instanceof ApiError && e.code === "file_exists")) throw e;
          if (window.confirm(t("files.replaceConfirm", { name: file.name }))) queued(await send(true));
        }
      }
    },
    onSettled: () => setSending(null),
  });

  const atRoot = dir === "";
  const entries = folder.data?.entries ?? [];
  const families = new Set(entries.flatMap((e) => (e.loader && LOADER_FAMILY[e.loader] ? [LOADER_FAMILY[e.loader]] : [])));
  const broken = entries.filter((e) => e.loader === "invalid").length;
  const error = act.error ?? sendFiles.error ?? restart.error;

  const pickFiles = (list: FileList | null) => {
    if (list?.length) sendFiles.mutate([...list]);
  };
  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setOver(false);
    if (!atRoot && !sendFiles.isPending) pickFiles(e.dataTransfer.files);
  };
  const newFolder = () => {
    const name = window.prompt(t("files.newFolderPrompt"))?.trim();
    if (name) act.mutate(() => api<JobRef>(`${base}/folder`, { method: "POST", body: { path: join(dir, name) } }));
  };
  const newFile = () => {
    const name = window.prompt(t("files.newFilePrompt"))?.trim();
    if (name) setOpen({ path: join(dir, name), exists: false });
  };
  const rename = (e: AppFileEntry) => {
    const name = window.prompt(t("files.renamePrompt", { name: e.name }), e.name)?.trim();
    if (name && name !== e.name)
      act.mutate(() => api<JobRef>(`${base}/move`, { method: "POST", body: { path: join(dir, e.name), to: join(dir, name) } }));
  };
  const remove = (e: AppFileEntry) => {
    if (window.confirm(t(e.kind === "dir" ? "files.deleteFolderConfirm" : "files.deleteConfirm", { name: e.name })))
      act.mutate(() => api<JobRef>(base, { method: "DELETE", query: { path: join(dir, e.name) } }));
  };

  if (open)
    return (
      <div className="grid gap-3">
        <Button variant="ghost" size="sm" className="justify-self-start" onClick={() => setOpen(null)}>
          ← {t("files.backToList")}
        </Button>
        <FileEditor
          base={`/apps/${app.id}`}
          path={open.path}
          exists={open.exists}
          canEdit
          onJob={(id) => {
            setChanged(true);
            onJob(id);
            if (!open.exists) setOpen(null); // created by the job: back to its folder
          }}
          onDirty={() => {}}
        />
      </div>
    );

  return (
    <div className="grid gap-4">
      <p className="text-sm text-muted-foreground">{t("files.intro", { path: `/srv/hivora/${app.slug}` })}</p>

      {changed && running && (
        <Alert tone="info" className="flex flex-wrap items-center justify-between gap-2">
          <span>{t("files.restartHint")}</span>
          <Button
            size="sm"
            variant="outline"
            loading={restart.isPending}
            disabled={restart.isPending}
            onClick={() =>
              restart.mutate({ id: app.id, action: "restart" }, { onSuccess: (job) => (setChanged(false), onJob(job.id)) })
            }
          >
            <RotateCw /> {t("files.restart")}
          </Button>
        </Alert>
      )}
      {families.size > 1 && <Alert tone="warn">{t("files.mixedLoaders", { loaders: [...families].join(", ") })}</Alert>}
      {broken > 0 && <Alert tone="danger">{t("files.brokenJars", { n: broken })}</Alert>}

      <div className="flex flex-wrap items-center justify-between gap-2">
        <nav aria-label={t("files.breadcrumb")} className="flex min-w-0 flex-wrap items-center gap-1 font-mono text-sm">
          <button type="button" className="flex items-center gap-1 rounded px-1 hover:bg-muted" onClick={() => setDir("")}>
            <HardDrive className="size-4" /> {app.slug}
          </button>
          {dir.split("/").filter(Boolean).map((part, i, parts) => (
            <span key={i} className="flex items-center gap-1">
              <ChevronRight className="size-3.5 text-muted-foreground" />
              <button type="button" className="rounded px-1 hover:bg-muted" onClick={() => setDir(parts.slice(0, i + 1).join("/"))}>
                {part}
              </button>
            </span>
          ))}
        </nav>
        <div className="flex flex-wrap gap-1">
          <Button size="sm" variant="ghost" aria-label={t("files.refresh")} title={t("files.refresh")} onClick={() => void folder.refetch()}>
            <RefreshCw />
          </Button>
          {!atRoot && (
            <>
              <Button size="sm" variant="outline" onClick={newFolder} disabled={act.isPending}>
                <FolderPlus /> {t("files.newFolder")}
              </Button>
              <Button size="sm" variant="outline" onClick={newFile}>
                <FilePlus /> {t("files.newFile")}
              </Button>
              <Button size="sm" onClick={() => picker.current?.click()} loading={sendFiles.isPending} disabled={sendFiles.isPending}>
                <Upload /> {t("files.upload")}
              </Button>
              <input
                ref={picker}
                type="file"
                multiple
                className="sr-only"
                aria-label={t("files.upload")}
                onChange={(e) => {
                  pickFiles(e.target.files);
                  e.target.value = "";
                }}
              />
            </>
          )}
        </div>
      </div>

      {sending && (
        <div className="grid gap-1" role="status">
          <div className="h-2 overflow-hidden rounded-full bg-muted">
            <div className="h-full bg-primary transition-[width]" style={{ width: `${Math.round(sending.progress * 100)}%` }} />
          </div>
          <span className="text-xs text-muted-foreground">
            {t("files.uploading", { name: sending.name, index: sending.index, count: sending.count, percent: Math.round(sending.progress * 100) })}
          </span>
        </div>
      )}
      {error && <Alert tone="danger">{errorMessage(error)}</Alert>}
      {folder.error && <Alert tone="danger">{errorMessage(folder.error)}</Alert>}

      <div
        onDragOver={(e) => {
          e.preventDefault();
          setOver(!atRoot);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={onDrop}
        className={cn("rounded-lg border transition-colors", over && "border-primary bg-primary/5")}
      >
        {!folder.data && !folder.error && <Skeleton className="h-40" />}
        {folder.data && entries.length === 0 && (
          <p className="px-3 py-6 text-center text-sm text-muted-foreground">{t(atRoot ? "files.noVolumes" : "files.empty")}</p>
        )}
        {entries.length > 0 && (
          <ul className="divide-y">
            {dir && (
              <li>
                <button type="button" className="flex w-full items-center gap-2 px-3 py-2 text-left text-sm text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground" onClick={() => setDir(dir.split("/").slice(0, -1).join("/"))}>
                  <CornerLeftUp className="size-4" /> {t("files.parent")}
                </button>
              </li>
            )}
            {entries.map((e) => (
              <Row
                key={e.name}
                entry={e}
                atRoot={atRoot}
                size={u.size(e.size)}
                date={new Date(e.modified * 1000).toLocaleString(lang)}
                href={`/api/v1${base}/download?${new URLSearchParams({ path: join(dir, e.name) })}`}
                busy={act.isPending}
                onOpen={() => (e.kind === "dir" ? setDir(join(dir, e.name)) : setOpen({ path: join(dir, e.name), exists: true }))}
                onRename={() => rename(e)}
                onRemove={() => remove(e)}
              />
            ))}
          </ul>
        )}
        {folder.data?.truncated && <p className="px-3 py-2 text-xs text-muted-foreground">{t("files.truncated")}</p>}
      </div>
      {!atRoot && <p className="text-xs text-muted-foreground">{t("files.dropHint")}</p>}
    </div>
  );
}

function Row({ entry: e, atRoot, size, date, href, busy, onOpen, onRename, onRemove }: {
  entry: AppFileEntry;
  atRoot: boolean; // the volumes themselves: browsed, never renamed or removed
  size: string;
  date: string;
  href: string;
  busy: boolean;
  onOpen: () => void;
  onRename: () => void;
  onRemove: () => void;
}) {
  const { t } = useI18n();
  const Icon = e.kind === "dir" ? Folder : e.kind === "link" ? Link2 : FileIcon;
  const usable = e.kind === "dir" || e.kind === "file";
  const dir = e.kind === "dir";
  return (
    <li className="group flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-1.5 transition-colors hover:bg-muted/50">
      <button
        type="button"
        disabled={!usable}
        onClick={onOpen}
        className="flex min-w-0 flex-1 cursor-pointer items-center gap-2 rounded-md py-1 text-left font-mono text-sm disabled:cursor-default disabled:opacity-60"
        title={e.kind === "link" ? t("files.linkHint") : t(dir ? "files.open" : "files.edit", { name: e.name })}
      >
        <Icon className={cn("size-4 shrink-0", dir ? "fill-primary/20 text-primary" : "text-muted-foreground")} />
        <span className={cn("truncate", dir && "font-medium")}>{e.name}</span>
        {e.loader && (
          <Badge className={cn(e.loader === "invalid" ? "bg-danger/15 text-danger" : "bg-muted text-foreground")}>
            {t(`files.loader.${e.loader}` as "files.loader.fabric")}
          </Badge>
        )}
        {dir && (
          <ChevronRight className="ml-auto size-4 shrink-0 text-muted-foreground transition-transform duration-200 group-hover:translate-x-0.5 group-hover:text-foreground" />
        )}
      </button>
      <span className="w-20 text-right text-xs text-muted-foreground tabular-nums">{e.kind === "file" ? size : ""}</span>
      <span className="hidden w-36 text-xs text-muted-foreground sm:inline">{date}</span>
      <div className="flex gap-0.5">
        {usable && (
          <Button size="sm" variant="ghost" asChild>
            <a href={href} download aria-label={t("files.download", { name: e.name })} title={t("files.download", { name: e.name })}>
              <Download />
            </a>
          </Button>
        )}
        {!atRoot && (
          <>
            <Button size="sm" variant="ghost" disabled={busy} onClick={onRename} aria-label={t("files.rename", { name: e.name })} title={t("files.rename", { name: e.name })}>
              <Pencil />
            </Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={onRemove} aria-label={t("files.delete", { name: e.name })} title={t("files.delete", { name: e.name })}>
              <Trash2 className="text-danger" />
            </Button>
          </>
        )}
      </div>
    </li>
  );
}
