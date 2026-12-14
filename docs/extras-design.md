# Extras no Batocera — desenho (manager de instalações persistentes)

> Objetivo: instalar no Batocera coisas além do sistema — jogos como o
> **Clone Hero** e emuladores/jogos por fora — **sem perder nada no
> `batocera-upgrade`** e sem reinventar o que o Batocera já faz.

## 1. O princípio que garante persistência

A imagem do Batocera é um squashfs somente-leitura; o upgrade troca a base
inteira. A partição **`userdata` (label SHARE)** é separada e nunca é tocada
pelo upgrade. Logo:

> **Regra de ouro: o manager só escreve em `/userdata/**`.**
> Nada em `/usr`, nada em rootfs, nada de `batocera-save-overlay`
> (overlay reaplicado sobre base nova quebra silenciosamente com libs
> antigas — último recurso, nunca o padrão).

Na nossa caixa isso é ainda melhor: `roms/` é um mount CIFS do Talos, então
o que for instalado sob `roms/ports/` mora no HDD do homelab e sobrevive até
a disco novo na box.

## 2. Os três trilhos de instalação (do mais seguro ao mais frágil)

### Trilho 1 — Pacotes oficiais (preferir sempre que existir)
O Content Downloader do Batocera é **pacman** com repositórios próprios;
CLI oficial: `batocera-store install/remove/list/refresh/update`.
Pacotes moram em `/userdata/system/pacman/pkg/` (+ DB em userdata) →
sobrevivem a upgrades e têm install/update/remove nativos.
O manager aqui só **embrulha** o `batocera-store` via SSH: listar
repos/disponíveis/instalados, instalar, remover, atualizar.
É assim que o addon do Eden funciona por baixo (AppImage em
`/userdata/system/switch/appimages/`), e como o **BUA (Batocera Unofficial
Add-Ons)** distribui o Clone Hero deles (`/userdata/system/add-ons/clonehero/`).

### Trilho 2 — Receita Ports (wiki oficial, ex.: Clone Hero manual)
Para o que não existe como pacote: receita versionada no manager que
reproduz exatamente o passo-a-passo da wiki do Batocera.

Clone Hero (x86_64 — nosso UM880 ✓), conforme a wiki `systems:ports`:

1. Baixar o build Linux oficial em clonehero.net (`.tar`).
2. Extrair em `/userdata/roms/ports/CloneHero/` → binário em
   `CloneHero/Standalone/clonehero` (`chmod +x`).
3. Launcher `/userdata/roms/ports/CloneHero.sh`:
   `cd CloneHero/Standalone && ./clonehero` (com `unclutter-remote`
   pra cursor, padrão da wiki).
4. Músicas do usuário em `/userdata/system/.clonehero/Songs/`
   (o jogo procura em `~/.clonehero`; symlink opcional a partir de
   `roms/ports/CloneHero/Songs` pra facilitar pelo SMB).
5. Refresh de gamelists no ES (Start → Game Settings → Refresh).

Aparece no menu **Ports**, sem tocar em configgen. Sobrevive porque é só
arquivo comum em userdata. Abertura inicial pede mouse/teclado uma vez
(setup de controle) — o manager deve avisar isso na tela de install.

### Trilho 3 — AppImage como Port (emuladores/jogos por fora)
Binário autocontido em `/userdata/system/<app>/appimages/*.AppImage` +
atrasador `.sh` em `roms/ports/` que executa o AppImage (passando `$1` se
for ROM). Mesmo padrão físico do addon do Eden, sem generator.
Pré-requisito: AppImage oficial do upstream (GitHub releases) — o manager
só instala de fonte oficial, com SHA-256 conferido.

### O que evitar (trilho 4, só sob demanda)
- **Generator de configgen próprio** em userdata (padrão addon Switch):
  emulador aparece como opção de sistema no ES, mas a API interna do
  configgen muda entre versões → quebra silenciosa pós-upgrade. Só vale
  pra item que vamos manter ativamente, com teste pós-update.
- **Overlay** (`batocera-save-overlay`) e qualquer escrita em rootfs.
- `.deb`/pacotes do sistema escritos fora de userdata.

## 3. Modelo do manager

- **Catálogo de receitas no código** (não inventário dinâmico):
  cada item = { nome, trilho (pacote/ports/appimage), fonte oficial
  (URL do release ou upload manual), destino userdata, launcher,
  paths gerenciados, verificação }.
- **Download**: manager baixa (internet do servidor dele) → staging →
  SCP, reaproveitando o pipeline de updates; fallback: usuário sobe o
  arquivo (útil quando o link oficial muda, ex.: clonehero.net).
  Alternativa futura: box baixar direto via wget/curl em SSH.
- **Ledger** (tabela própria, padrão atual): nome, versão, SHA-256,
  paths instalados, status, ts. Source of truth pra "o que está instalado".
- **Uninstall cirúrgico**: remove só os paths do ledger; dados do usuário
  (Songs, saves, configs) ficam — purga é ação explícita separada.
- **Verify pós-upgrade** (botão "Re-verify extras"): confere existência,
  bit executável e libs (`ldd` sem "not found") de cada extra; reaplica
  blocos gerenciados se necessário; reporta drift (instalado ≠ pinado).
- **custom.sh**: só blocos marcados
  `# >>> batocera-control:<nome> … # <<< batocera-control:<nome>`,
  com backup do arquivo antes de editar (mesmo padrão do batocera.conf).
  Serviços persistentes usam o mecanismo de serviços do Batocera
  (`/userdata/system/services/` + `batocera-services`, como o Zaparoo).

## 4. Persistência por camada (resumo)

| Camada | Onde mora | Sobrevive ao upgrade? |
|---|---|---|
| Sistema Batocera | squashfs `/` | — (é substituído) |
| ROMs/bios/saves | `roms/ bios/ saves/` no Talos (CIFS) | ✅ sempre |
| Ports instalados | `roms/ports/…` no Talos (CIFS) | ✅ sempre |
| Pacotes (pacman/addons) | `/userdata/system/pacman/`, `add-ons/`, `switch/appimages/` | ✅ DB e arquivos em userdata |
| Configs/saves de emuladores | `/userdata/system/configs/`, `saves/` | ✅ |
| custom.sh / services | `/userdata/system/` | ✅ |
| Overlay (`save-overlay`) | diff do rootfs reaplicado | ⚠️ frágil entre majors — evitar |
| Generator de configgen custom | userdata, mas API do configgen muda | ⚠️ revisar a cada major |

## 5. Sequência sugerida

1. **Clone Hero via receita Ports** (trilho 2) — valida o modelo inteiro
   (download/upload do `.tar`, launcher, ledger, verify, uninstall)
   sem depender de configgen.
2. **Página Extras** embrulhando `batocera-store` (trilho 1): listar
   repositórios/pacotes instalados, instalar/remover/atualizar.
3. **AppImage genérico como Port** (trilho 3) quando houver um segundo
   caso concreto pra justificar o molde.
4. Generator custom (trilho 4) só com caso concreto + teste pós-update.

## 6. Decisão registrada (13/12/2026): SEM BUA — implementação própria

O BUA foi **explicitamente recusado**: apps dele se perdem após updates
maiores do Batocera (o mecanismo deles se apoia em ganchos frágeis entre
versões). Em vez disso:

- **Trilho 1 fica só com repositórios oficiais** configurados na caixa —
  o manager nunca adiciona repo de terceiros ao `pacman.conf`.
- **Receitas próprias do manager** (trilhos 2/3) são o caminho persistente:
  Clone Hero (receita da wiki) e o instalador genérico de **AppImage**
  (`/userdata/system/<slug>/appimages/` + launcher em Ports), com ledger,
  verify pós-upgrade e uninstall cirúrgico — tudo só em `/userdata`.

## 7. Decisões pendentes

- Fonte do Clone Hero na v1: URL oficial configurada na receita vs.
  upload manual do `.tar` (link do clonehero.net pode mudar/gated).
- Adicionar o repo do BUA ao `pacman.conf` (via manager, com backup)
  pra ganhar o catálogo deles, ou manter só receitas próprias?
- Download na box (wget via SSH) vs. no manager (staging+SCP)?
