# Sauvegardes

## Le panel

L'état propre au panel est petit : sa base (`hivora.db`), sa clé maître (`secret.key`, qui
chiffre les secrets de vos applications) et ses options de lancement (`install.env`).

- Il est sauvegardé automatiquement **avant chaque mise à jour** et **avant chaque migration
  de la base**, dans `/opt/hivora/data/backups/_hivora/` (les 5 archives les plus récentes
  sont gardées).
- Pour le sauvegarder maintenant :
  ```sh
  sudo docker exec hivora python -m hivora backup-self
  ```
- **Système → Santé du panel** affiche la date de la dernière archive.

Gardez une copie de ces archives ailleurs : sans `secret.key`, les secrets de vos
applications ne peuvent plus être lus.

## Les applications

Chaque application a une carte **Sauvegardes** (sur sa page) : sauvegarder maintenant, ou
selon un horaire, avec une rétention. Les archives sont écrites dans
`/opt/hivora/data/backups/<application>/` ; elles se restaurent ou se téléchargent depuis la
même carte.

### Ce qu'une sauvegarde contient

Hivora lit ce que Docker monte réellement dans chaque conteneur de l'application, quelle que
soit sa forme (application du catalogue, conteneur personnalisé, « Mon compose ») :

- les **dossiers** montés (`/srv/hivora/<application>/…`, ou à côté du fichier compose) ;
- les **volumes Docker**, nommés ou anonymes ;
- les **fichiers écrits dans le conteneur lui-même**, hors de tout volume. Ils sont
  sauvegardés, mais Docker les perd à chaque mise à jour de l'application : la carte le
  signale, déclarez un volume pour les garder.

La carte liste ces éléments, chacun avec un interrupteur. Sont exclus par défaut les caches,
les médias et les fichiers de jeu retéléchargeables (le modèle les marque `backup: false`),
ainsi que la configuration qu'Hivora réécrit lui-même (sites d'un serveur web, routes du
proxy). Les montages en lecture seule et ceux de l'hôte (`/etc/localtime`, socket Docker)
ne sont jamais sauvegardés.

### Bases de données

Par défaut, l'application est arrêtée le temps de la copie : les fichiers sont alors
cohérents. Si vous décochez « Arrêter l'app pendant la sauvegarde », les bases Postgres,
MySQL et MariaDB sont **exportées** (`pg_dumpall`, `mysqldump` / `mariadb-dump`) au lieu
d'être copiées ; à la restauration, la base repart vide puis l'export y est rechargé.

### Restaurer

La restauration supprime les conteneurs de l'application et ses volumes Docker, les recrée
vides, y remet les données de l'archive (propriétaires conservés), recharge les exports de
base, puis relance l'application si elle tournait. Les anciennes sauvegardes (fichiers
`.tar.gz`) se restaurent toujours comme avant.

## Tout, pour reconstruire ailleurs

Copiez ces deux dossiers (Hivora et les applications arrêtés, ou depuis un instantané du
système de fichiers) :

- `/opt/hivora/data` : le panel, les fichiers compose des applications et leurs sauvegardes
- `/srv/hivora` : les données des applications (volumes)

Sur la nouvelle machine, remettez-les aux mêmes chemins et lancez l'installeur.
