"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Archive, Download, RotateCcw, Save, Trash2 } from "lucide-react";
import { useState } from "react";

import { CollapsibleCard } from "@/components/collapsible-card";
import { ScheduleFields } from "@/components/schedule-fields";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Input, Switch } from "@/components/ui/input";
import { units } from "@/features/activity/host-charts";
import { api, type JobRef } from "@/lib/api/client";
import { keys } from "@/lib/api/hooks";
import type { components } from "@/lib/api/schema";
import { useI18n } from "@/lib/i18n";

type Overview = components["schemas"]["BackupsOut"];
type Schedule = components["schemas"]["ScheduleIO"];
type Item = components["schemas"]["ItemOut"];

/** What a backup holds, as Docker runs the app; each item kept or left out by hand. */
function Content({ appId, items, onSaved }: { appId: number; items: Item[]; onSaved: () => void }) {
  const { t, errorMessage } = useI18n();
  const save = useMutation({
    mutationFn: (body: Record<string, boolean>) => api(`/apps/${appId}/backups/content`, { method: "PUT", body }),
    onSuccess: onSaved,
  });
  const layers = items.filter((i) => i.kind === "layer");
  return (
    <div className="grid gap-2">
      <p className="text-sm font-medium">{t("backups.content")}</p>
      <ul className="divide-y rounded-lg border text-sm">
        {items.map((i) => (
          <li key={i.key} className="flex flex-wrap items-center gap-x-3 gap-y-1 p-2.5">
            <Switch
              checked={i.included}
              disabled={save.isPending}
              aria-label={i.key}
              onChange={(e) => save.mutate({ [i.key]: e.target.checked })}
            />
            <span className="font-mono text-xs">{i.service}</span>
            <span className="font-mono text-xs">{i.kind === "layer" ? t("backups.item.layer") : i.path}</span>
            {i.kind !== "layer" && <span className="rounded-full bg-muted px-2 py-0.5 text-xs">{t(i.kind === "bind" ? "backups.item.bind" : "backups.item.volume")}</span>}
            {!i.default && <span className="text-xs text-muted-foreground">{t("backups.item.cache")}</span>}
            {i.engine && <span className="text-xs text-muted-foreground">{t("backups.item.db")}</span>}
          </li>
        ))}
      </ul>
      {layers.map((i) => (
        <Alert key={i.key} tone="warn">{t("backups.layerWarn", { service: i.service })}</Alert>
      ))}
      {save.error && <Alert tone="danger">{errorMessage(save.error)}</Alert>}
    </div>
  );
}

function ScheduleForm({ appId, initial, timezone, onSaved }: { appId: number; initial: Schedule; timezone: string; onSaved: () => void }) {
  const { t, errorMessage } = useI18n();
  const [s, setS] = useState(initial);
  const set = (patch: Partial<Schedule>) => setS({ ...s, ...patch });
  const save = useMutation({
    mutationFn: () => api(`/apps/${appId}/backups/schedule`, { method: "PUT", body: s }),
    onSuccess: onSaved,
  });
  return (
    <form
      className="grid gap-3 rounded-md border bg-muted/30 p-3"
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate();
      }}
    >
      <label className="flex items-center gap-2 text-sm font-medium">
        <Switch checked={s.enabled} onChange={(e) => set({ enabled: e.target.checked })} /> {t("backups.auto")}
      </label>
      <div className="flex flex-wrap items-end gap-3 text-sm">
        <ScheduleFields value={s} onChange={set} timezone={timezone} />
        <label className="grid gap-1">
          {t("backups.keep")}
          <Input type="number" min={1} max={365} className="h-9 w-24" value={s.keep} onChange={(e) => set({ keep: Number(e.target.value) })} />
        </label>
      </div>
      <label className="flex items-center gap-2 text-sm">
        <Switch checked={s.stop} onChange={(e) => set({ stop: e.target.checked })} /> {t("backups.stop")}
      </label>
      <Button type="submit" size="sm" variant="outline" className="justify-self-start" loading={save.isPending} disabled={save.isPending}>
        <Save /> {t("common.save")}
      </Button>
      {save.error && <Alert tone="danger">{errorMessage(save.error)}</Alert>}
    </form>
  );
}

/** Backups of everything the app writes: on demand, on a schedule, restore, download. */
export function BackupsCard({ appId, onJob }: { appId: number; onJob: (id: number) => void }) {
  const { t, lang, errorMessage } = useI18n();
  const qc = useQueryClient();
  const key = [...keys.app(appId), "backups"];
  const [open, setOpen] = useState(false);
  const { data, error } = useQuery({ queryKey: key, queryFn: () => api<Overview>(`/apps/${appId}/backups`), enabled: open, refetchInterval: 10_000 });
  const refresh = () => qc.invalidateQueries({ queryKey: key });
  const act = useMutation({
    mutationFn: (f: () => Promise<JobRef | unknown>) => f(),
    onSuccess: (res) => {
      if (res && typeof res === "object" && "id" in res) onJob((res as JobRef).id);
      void refresh();
    },
  });
  const size = units(lang).size;
  return (
    <CollapsibleCard
      storageKey="app.backups"
      className="lg:col-span-2"
      onToggle={setOpen}
      title={
        <>
          <Archive className="size-5" /> {t("backups.title")}
        </>
      }
      aside={data?.schedule.enabled && data.next_run_at && (
        <span className="text-xs text-muted-foreground">{t("backups.next", { when: new Date(data.next_run_at).toLocaleString(lang) })}</span>
      )}
    >
      {error && <Alert tone="danger">{errorMessage(error)}</Alert>}
      {data && (
        <div className="grid gap-4">
          {data.items.length === 0 ? (
            <p className="text-sm text-muted-foreground">{t("backups.nothing")}</p>
          ) : (
            <>
              <p className="text-sm text-muted-foreground">{t("backups.help")}</p>
              <Content appId={appId} items={data.items} onSaved={refresh} />
              <ScheduleForm key={JSON.stringify(data.schedule)} appId={appId} initial={data.schedule} timezone={data.timezone} onSaved={refresh} />
              <Button className="justify-self-start" loading={act.isPending} disabled={act.isPending} onClick={() => act.mutate(() => api<JobRef>(`/apps/${appId}/backups`, { method: "POST" }))}>
                <Archive /> {t("backups.now")}
              </Button>
            </>
          )}
          {act.error && <Alert tone="danger">{errorMessage(act.error)}</Alert>}
          {data.backups.length > 0 && (
            <ul className="divide-y rounded-lg border text-sm">
              {data.backups.map((b) => (
                <li key={b.id} className="flex flex-wrap items-center gap-3 p-3">
                  <span className="font-medium">{new Date(b.created_at).toLocaleString(lang)}</span>
                  <span className="rounded-full bg-muted px-2 py-0.5 text-xs">{b.scheduled ? t("backups.kindAuto") : t("backups.kindManual")}</span>
                  <span className={`text-xs ${b.status === "failed" ? "text-danger" : "text-muted-foreground"}`}>
                    {b.status === "ok" ? size(b.size) : b.status === "failed" ? t("backups.status.failed") : t("backups.status.pending")}
                  </span>
                  <span className="ml-auto flex gap-1">
                    {b.status === "ok" && (
                      <>
                        <Button size="sm" variant="ghost" asChild>
                          <a href={`/api/v1/apps/${appId}/backups/${b.id}/download`} download title={t("backups.download")} aria-label={t("backups.download")}>
                            <Download />
                          </a>
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          title={t("backups.restore")}
                          aria-label={t("backups.restore")}
                          loading={act.isPending}
                          onClick={() => window.confirm(t("backups.restoreConfirm", { when: new Date(b.created_at).toLocaleString(lang) })) && act.mutate(() => api<JobRef>(`/apps/${appId}/backups/${b.id}/restore`, { method: "POST" }))}
                        >
                          <RotateCcw />
                        </Button>
                      </>
                    )}
                    <Button
                      size="sm"
                      variant="ghost"
                      title={t("backups.delete")}
                      aria-label={t("backups.delete")}
                      loading={act.isPending}
                      onClick={() => window.confirm(t("backups.deleteConfirm")) && act.mutate(() => api(`/apps/${appId}/backups/${b.id}`, { method: "DELETE" }))}
                    >
                      <Trash2 className="text-danger" />
                    </Button>
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </CollapsibleCard>
  );
}
