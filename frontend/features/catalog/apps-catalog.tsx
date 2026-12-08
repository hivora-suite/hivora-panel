"use client";

import { BadgeCheck } from "lucide-react";
import Link from "next/link";
import { useMemo, useState } from "react";

import { AppIcon } from "@/components/app-icon";
import { useSession } from "@/components/app-shell";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { TileSkeletons } from "@/components/ui/skeleton";
import { useSystemInfo, useTemplates } from "@/lib/api/hooks";
import { useI18n, type MessageKey } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type Kind = "games" | "apps" | "addons";
// Security labs live only in the Cybersecurity space and Hivora add-ons in their own group,
// never in the normal catalog.
export const kindOf = (category: string): Kind | "labs" =>
  category === "games" ? "games" : category === "security-lab" ? "labs" : category === "hivora-addon" ? "addons" : "apps";

export function AppsCatalog({ kind }: { kind: Kind }) {
  const { t, l } = useI18n();
  const { can } = useSession();
  const { data: templates, isPending } = useTemplates();
  const { data: system } = useSystemInfo();
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState("all");

  const ofKind = useMemo(
    () => (templates ?? []).filter((tp) => kindOf(tp.category) === kind),
    [templates, kind],
  );
  const categories = useMemo(() => ["all", ...new Set(ofKind.map((tp) => tp.category))], [ofKind]);
  const visible = ofKind.filter((tp) => {
    const q = query.trim().toLowerCase();
    const text = `${tp.name} ${l(tp.description)} ${tp.tags.join(" ")}`.toLowerCase();
    return (category === "all" || tp.category === category) && (!q || text.includes(q));
  });

  return (
    <>
      <div className="mb-5 flex flex-wrap items-center gap-2 rounded-lg border surface p-3">
        {categories.map((c) => (
          <button
            key={c}
            onClick={() => setCategory(c)}
            className={cn(
              "rounded-full border px-3 py-1 text-sm transition-colors",
              category === c
                ? "btn-solid border-primary font-medium text-primary-foreground [--btn:var(--primary)]"
                : "bg-card text-muted-foreground hover:bg-muted hover:text-foreground",
            )}
          >
            {t(`catalog.category.${c}` as MessageKey)}
          </button>
        ))}
        {system && (
          <Badge className="ml-auto" title={t("catalog.hostArchHelp")}>
            {t("catalog.hostArch", { arch: t(`arch.${system.arch}` as MessageKey) })}
          </Badge>
        )}
        <Input
          className={system ? "w-64" : "ml-auto w-64"}
          placeholder={t("catalog.search")}
          aria-label={t("catalog.search")}
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
      </div>
      {isPending && <TileSkeletons label={t("common.loading")} count={4} />}
      {/* Managed natively by Hivora (its own panels) first, then the rest of the catalog. */}
      {[
        { key: "native", items: visible.filter((tp) => tp.verified) },
        { key: "others", items: visible.filter((tp) => !tp.verified) },
      ].map(({ key, items }) =>
        items.length > 0 && (
          <section key={key} aria-label={t(`catalog.section.${key}` as MessageKey)} className="mb-8">
            <h2 className="mb-3 text-lg font-semibold">{t(`catalog.section.${key}` as MessageKey)}</h2>
            <div className="grid grid-cols-[repeat(auto-fill,minmax(18rem,1fr))] gap-4">
              {items.map((tp, i) => (
                <Card
                  key={tp.slug}
                  role="article"
                  aria-label={tp.name}
                  className="card-interactive animate-enter flex flex-col gap-3 p-5"
                  style={{ animationDelay: `${Math.min(i, 10) * 30}ms` }}
                >
                  <div className="flex items-center gap-3">
                    <AppIcon src={tp.icon_url} name={tp.name} className="size-12" />
                    <div>
                      <div className="font-medium">{tp.name}</div>
                      <div className="font-mono text-xs text-muted-foreground">v{tp.version}</div>
                    </div>
                    {tp.verified && (
                      <Badge className="ml-auto gap-1 border-ok/50 text-ok" title={t("catalog.verifiedHelp")}>
                        <BadgeCheck className="size-3.5" /> {t("catalog.verified")}
                      </Badge>
                    )}
                  </div>
                  <p className="flex-1 text-sm text-muted-foreground">{l(tp.description)}</p>
                  <div className="flex flex-wrap gap-1">
                    {tp.tags.map((tag) => (
                      <Badge key={tag}>{tag}</Badge>
                    ))}
                  </div>
                  {!tp.compatible ? (
                    <Badge className="self-start border-warn/50 text-warn" title={t("catalog.incompatibleHelp")}>
                      {tp.arch.length === 1 ? t(`catalog.only.${tp.arch[0]}` as MessageKey) : t("catalog.incompatible")}
                    </Badge>
                  ) : (
                    can("operator") && (
                      <Button asChild className="self-start">
                        <Link href={`/deploy/?template=${tp.slug}`}>{t("action.deploy")}</Link>
                      </Button>
                    )
                  )}
                </Card>
              ))}
            </div>
          </section>
        ),
      )}
    </>
  );
}
