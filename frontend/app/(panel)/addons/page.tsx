"use client";

import { ExternalLink } from "lucide-react";
import Link from "next/link";

import { AppIcon } from "@/components/app-icon";
import { PageHeader } from "@/components/app-shell";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { AppsCatalog } from "@/features/catalog/apps-catalog";
import { useApps, useTemplates } from "@/lib/api/hooks";
import { useI18n } from "@/lib/i18n";
import { webAddress } from "@/lib/utils";

/** The Hivora suite's own tools: installed ones to open, then the ones to install. */
export default function AddonsPage() {
  const { t } = useI18n();
  const { data: apps } = useApps();
  const { data: templates } = useTemplates();
  const addons = new Set(templates?.filter((tp) => tp.category === "hivora-addon").map((tp) => tp.slug));
  const installed = (apps ?? []).filter((a) => a.template && addons.has(a.template));
  return (
    <>
      <PageHeader title={t("nav.group.addons")} />
      <p className="mb-5 text-muted-foreground">{t("addons.intro")}</p>
      <section aria-label={t("addons.installed")} className="mb-8">
        <h2 className="mb-3 text-lg font-semibold">{t("addons.installed")}</h2>
        {installed.length === 0 && <p className="text-sm text-muted-foreground">{t("addons.none")}</p>}
        <div className="grid grid-cols-[repeat(auto-fill,minmax(18rem,1fr))] gap-4">
          {installed.map((a) => {
            const url = webAddress(a.web ?? {});
            return (
              <Card key={a.id} className="card-interactive flex items-center gap-3 p-4">
                <Link href={`/app/?id=${a.id}`} className="flex min-w-0 flex-1 items-center gap-3">
                  <AppIcon src={a.icon_url} name={a.name} />
                  <span className="truncate font-medium">{a.name}</span>
                </Link>
                {url && (
                  <Button asChild size="sm">
                    <a href={url} target="_blank" rel="noreferrer">
                      <ExternalLink /> {t("addons.open")}
                    </a>
                  </Button>
                )}
              </Card>
            );
          })}
        </div>
      </section>
      <h2 className="mb-3 text-lg font-semibold">{t("addons.available")}</h2>
      <AppsCatalog kind="addons" />
    </>
  );
}
