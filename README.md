# FabSeeker

Un plugin Claude Code qui cherche dans **ta** bibliothèque Fab et installe les assets dans ton projet Unreal Engine 5.8.

Tu demandes « il me faut un village médiéval pour ce niveau » ; Claude cherche dans tout ce que tu possèdes, compare les meilleurs candidats, images à l'appui, puis télécharge celui que tu choisis dans le projet ouvert.

## Comment ça marche

- **Index local** : la liste de toute ta bibliothèque est gardée dans `~/.fabseeker/index.json`. La recherche fonctionne sans ouvrir Unreal.
- **Outils officiels d'Epic** : la lecture de la bibliothèque et l'installation passent par les outils Fab fournis avec Unreal 5.8, dans l'éditeur ouvert. C'est l'éditeur qui garde ta connexion ; FabSeeker ne voit ni mot de passe ni jeton.
- **Pages Fab** : quand il manque des infos sur un asset, Claude lit sa page publique dans son navigateur et les garde dans l'index. Seulement pour les candidats qu'il compare : Fab bloque l'aspiration en masse.
- **Aperçus** : Claude regarde les images des candidats pour juger leur style, et te montre une planche pour choisir.
- **Seulement ta bibliothèque Fab** : la recherche ne lit aucun autre dossier de ton disque. Elle signale les assets que l'Epic Games Launcher a déjà téléchargés sur ce PC.

## Installation

Il faut Unreal Engine 5.8, Python 3.9 ou plus, et Windows (ailleurs, l'installation demande `--any-project`, car le projet ouvert ne peut pas être vérifié).

```
claude plugin marketplace add MasterBougli/FabSeeker
claude plugin install fabseeker@fabseeker
```

Le dépôt est public : pas besoin de compte GitHub ni d'invitation.

Pour recevoir une nouvelle version :

```
claude plugin marketplace update fabseeker
claude plugin update fabseeker@fabseeker
```

## Première utilisation

Demande simplement à Claude, ou lance toi-même `python fabseeker/scripts/fab.py <commande>` :

1. `setup --project <projet>` montre ce qu'il faut activer dans le projet ; `--apply` l'écrit (avec une copie `.fabseeker.bak` des fichiers modifiés).
2. Ouvre le projet dans Unreal, puis `signin` pour te connecter à Fab. Une seule fois par machine.
3. `sync` lit toute la bibliothèque.
4. `sync --details 200` ajoute descriptions et tags, 200 assets à la fois. La recherche devient bien meilleure, car beaucoup de titres ne disent pas ce que contient le pack.

`preview <id> <id>` télécharge les images et écrit la planche dans `~/.fabseeker/preview.html`.

`install <id>` affiche l'espace libre et refuse sous 20 Go (`--low-disk` pour passer outre), car Fab n'indique pas la taille des packs. Il attend ensuite la fin de l'import et dit où l'asset est arrivé.

`status` dit où tu en es.

## En équipe : FabTeam

Un dossier `FabTeam/`, rangé dans le dépôt Git du projet, dit qui possède quoi et ce que le projet utilise. Chaque membre installe FabSeeker, puis demande à Claude ou lance `python fabseeker/scripts/team.py <commande> --project <projet>` :

- `share --name Kevin` écrit la liste de ce que tu possèdes. Les autres voient donc tes achats : c'est à chacun de choisir. À refaire après un `sync`.
- La fiche d'un asset s'écrit toute seule après `fab.py install`. `use <id> --folder Content/Village --why "rue principale"` la corrige, ou l'écrit pour un asset arrivé autrement.
- `check` dit ce qui manque : fichiers absents chez toi, assets oubliés dans Git, licences à vérifier.
- `unuse <id>` et `unshare` retirent une fiche ou ta liste.

Rien n'est envoyé tout seul : c'est toi qui fais le commit et le push.

**Licence Fab** (section 5 de l'[EULA](https://www.fab.com/eula)) : le propriétaire d'un pack peut le partager avec ceux qui travaillent sur le projet, dans un dépôt **privé**. Les plugins de code sont limités au nombre d'utilisateurs payés. Les anciens assets du Marketplace peuvent avoir une autre licence : `check` les marque « à vérifier ».

## Limites

- L'éditeur doit être ouvert, sur le bon projet, pour installer. FabSeeker refuse si c'est un autre projet.
- Quelques assets ne sont connus que de l'Epic Games Launcher : la recherche les trouve et le signale, mais il faut les ajouter au projet depuis le Launcher.
- Un asset retiré de la vente reste à toi, mais Fab n'a plus de description pour lui.
- Les projets complets (« complete project ») ne s'ajoutent pas à un projet existant : c'est une limite d'Epic.
- Les outils Fab d'Unreal sont expérimentaux et peuvent changer avec une mise à jour.

## Tests

```
python -m unittest discover tests
```
