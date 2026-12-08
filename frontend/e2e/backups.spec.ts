import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";

import { expect, test } from "./test";

import { deployNginx, openAppMenu, signIn } from "./helpers";

// The app's backups card: a manual backup taken, then restored (the volume's file is back
// as it was when archived).
test("backups: back up now, then restore the data", async ({ page }) => {
  await signIn(page);
  const id = (await deployNginx(page, "Coffre", 8360)).app.id;
  const html = "/tmp/hivora-e2e/srv/coffre/html";
  mkdirSync(html, { recursive: true });
  writeFileSync(`${html}/index.html`, "version 1");

  await page.goto(`/app/?id=${id}`);
  await openAppMenu(page, "Sauvegardes"); // the app's menu: a side panel
  // What a backup holds, read from the container's mounts: the site's folders, not the
  // configuration Hivora writes again.
  const htmlItem = page.getByRole("listitem").filter({ hasText: "/usr/share/nginx/html" });
  await expect(htmlItem.getByRole("switch")).toBeChecked();
  const conf = page.getByRole("listitem").filter({ hasText: "/etc/nginx/hivora.d" });
  await expect(conf).toContainText("exclu par défaut");
  await expect(conf.getByRole("switch")).not.toBeChecked();
  await page.getByRole("button", { name: "Sauvegarder maintenant" }).click();
  const row = page.getByRole("listitem").filter({ hasText: "manuelle" });
  await expect(row).toHaveCount(1);
  await expect(row.getByLabel("Télécharger l'archive")).toBeVisible({ timeout: 20_000 }); // archived
  const backups = async () => (await (await page.request.get(`/api/v1/apps/${id}/backups`)).json()).backups;
  expect((await backups()).map((b: { status: string; scheduled: boolean }) => [b.status, b.scheduled])).toEqual([["ok", false]]);

  writeFileSync(`${html}/index.html`, "version 2");
  page.once("dialog", (d) => void d.accept());
  await row.getByRole("button", { name: "Restaurer cette sauvegarde" }).click();
  // The folder is emptied, then filled again: read only once the file is back.
  const read = () => (existsSync(`${html}/index.html`) ? readFileSync(`${html}/index.html`, "utf8") : "");
  await expect.poll(read, { timeout: 20_000 }).toBe("version 1");
});
