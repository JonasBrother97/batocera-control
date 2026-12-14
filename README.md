# Batocera Control

App web companheira para controlar um Batocera pela rede: configurações,
resolução, biblioteca e instalação de updates/DLC a partir de arquivos seus.

```
Browser/celular ──HTTPS──> batocera-control (FastAPI + SQLite)
                              │  SSH/SCP (chave ed25519)
                              └──> Batocera (MINISFORUM UM880 Plus, v44-dev)
```

Sem agente na caixa, sem API oficial do Batocera: tudo via SSH nos CLIs e
arquivos que o próprio sistema já usa. Nenhum conteúdo é baixado de
terceiros — uploads são arquivos do usuário, validados e registrados.

## O que faz (v1)

| Área | Função |
|---|---|
| Sistema | versão/kernel/uptime/disco/temperaturas (hwmon), áudio (`batocera-audio list`), logs, reboot/shutdown/restart do ES |
| Resolução | lista modos reais da saída via `wlr-randr` na sessão labwc (`WAYLAND_DISPLAY=wayland-0 XDG_RUNTIME_DIR=/run`); aplica `global.videomode`/`es.resolution`/`global.videooutput` com backup automático e rollback |
| Configuração | editor do `batocera.conf` **dirigido pelo schema da própria versão**: global e por sistema vêm de `/usr/share/emulationstation/es_features.cfg` (menus, escolhas, sliders, presets como `videomodes`/`shaderset`/`bezel` resolvidos na caixa), o vínculo sistema→emulador de `es_systems.cfg`, e por jogo no diálogo da Library (chaves `sistema["rom"].opção`). Segredos redigidos, backup datado a cada gravação, fallback para as chaves existentes em builds sem esse arquivo |
| Updates — instalados | títulos instalados do RPCS3 (nome e ID lidos do `PARAM.SFO`), consultável dentro da aba Updates |
| Updates/DLC — PS3 | upload `.pkg`/`.rap` → SCP pra caixa → `rpcs3 --installpkg` (timeout + verificação por title dir em `dev_hdd0/game`) |
| Updates/DLC — Switch | upload `.nsp`/`.xci` → extrai `.nca`/`.tik` (PFS0/HFS0) → copia pro `Contents/registered` do Eden (addon) ou Ryujinx, com rollback por arquivo |
| Histórico | ledger SQLite de instalações e eventos; rollback remove só arquivos copiados pela instalação |
| SMB | fonte de arquivos no share Samba: scan automático (pula ROMs de jogos), dropdown do que foi achado e browser de pastas; fetch baixa pra staging da app e entra no mesmo pipeline de install. Config em Connection → SMB share (padrão: share guest da própria caixa) |
| PSN updates | busca de title updates PS3 nos servidores oficiais da Sony por title ID (estilo Rusty-PSN/PySN): lista versões, baixa com verificação SHA-1, salva cópia em `roms/ps3_update/update/` no SMB e instala via RPCS3. DLC não vem por essa via (só PSN Store) |
| i18n | UI em inglês com toggle EN/PT-BR (`localStorage`); mensagens do backend em inglês |

Arquivos já encontrados no SMB atual: `roms/switch_update/update/*.nsp` e
`roms/switch_update/dlc/*.nsp` (no share do Talos, visível também pelo
mount `roms/` da caixa). O fetch baixa o arquivo pra app e o install copia
pra caixa via SCP — em arquivo grande são duas transferências na LAN
(extração on-box é otimização futura).

## Decisões (Fase 0, verificadas na caixa real em 10/12/2026)

- Batocera **44-dev**, kernel 7.2.8, UM880 Plus (`192.168.0.181`, mDNS `batocera.local`).
- `/userdata` é NVMe local; `roms/`, `bios/`, `saves/` são mounts CIFS do
  Talos (`192.168.0.152`, share do `batocera-smb`). Configs e dados dos
  emuladores são locais → toda escrita de config/update vai por SSH/SCP.
- **Eden é o addon do Batocera** (`/userdata/system/switch/appimages/eden-emu.AppImage`),
  não instalação manual. O addon integra com configgen, `prod.keys` e
  sobrevive a updates; nossa app não gerencia binário de emulador, só
  arquivos/config nos caminhos que o addon já usa. Ryujinx/Citron têm
  config mas sem binário hoje — o instalador detecta e só age se o
  diretório `registered` existir.
- Chave SSH: o dropbear desta build lê **`/userdata/system/.ssh/authorized_keys`**
  (não `/root/.ssh`). O botão "Instalar chave via senha" grava lá (e nos
  fallbacks) e testa o login sem senha.
- RPCS3 **não tem firmware instalado** (`Missing Firmware` no log) — updates
  via `--installpkg` devem funcionar, mas rodar jogos pode exigir o firmware.
- O `batocera.conf` guarda senha/token do RetroAchievements em texto puro:
  a app nunca devolve esses valores à UI nem grava o conf bruto localmente.

## Logs

- **Padrão**: uma linha por requisição no **stdout**, em texto, com request id,
  método, rota, status, duração e IP. Nada de log de framework duplicado.
- **`LOG_FORMAT=json`**: mesma informação em JSON, uma linha por evento
  (`ts, level, logger, msg, req, ...campos`), pronto para Loki/Vector/CloudWatch.
- **`LOG_LEVEL`**: `debug|info|warning|error` (debug inclui cada comando SSH e o
  motivo de falhas).
- **`LOG_FILE=/data/app.log`**: opcional; grava também em arquivo rotativo
  (5 MB × 3), útil quando roda fora de container/systemd com journald.
- **`LOG_SLOW_MS=2000`**: requisições acima disso viram `slow request` em WARNING;
  `5xx` sempre em ERROR com stack trace.
- **Auditoria**: ações de negócio (config aplicada, instalação, rollback, power,
  preset, updates PSN) vão para o log (`logger=batocera.audit`) **e** para o
  ledger em SQLite que a aba Histórico mostra.
- **Segredos são redigidos** antes de escrever: `password`, `token`, `secret`,
  `*key=...`, `--password ...` e chaves SSH aparecem como `***`.

Exemplo (texto):

```
2026-12-14T11:20:33-0300 INFO    batocera.access        req=ba9c9d8c request method=GET path=/api/system/info status=200 ms=81.2 ip=192.168.0.50
2026-12-14T11:20:35-0300 WARN    batocera.access        slow request method=POST path=/api/config/apply status=200 ms=1310.3 ip=192.168.0.50
2026-12-14T11:20:35-0300 INFO    batocera.audit         config detail=resolution (backup batocera.conf.bak.20261214-112035.aa11bb)
```

## Portabilidade (roda em qualquer setup)

Nada assume o homelab: tudo que toca o Batocera passa por caminhos
configuráveis, com default de uma instalação limpa.

- **Settings** (botão no topo) guarda: endereço/porta/usuário e autenticação
  (chave ou senha), SMB opcional, e os caminhos.
- **Caminhos** (`/api/settings/paths`): `userdata`, `roms`, `configs`, `saves`,
  `updates_root` (onde ficam `*_update`), `share_roms` (pasta dentro do share),
  `es_features.cfg`, `es_systems.cfg`, `shaders`, `decorations`, `imports`,
  `agent_dir`, árvores por emulador (`rpcs3`, `eden`, `ryujinx`). Os valores
  aceitam template com outras chaves: `roms = "{userdata}/roms"`.
- Mudar `userdata` reposiciona **tudo** que é derivado dele (roms, configs,
  saves, conf, logs) de uma vez; "Restore defaults" volta ao padrão.
- **Primeira execução**: sem `settings.json`, a app abre o assistente já
  preenchido com os defaults, para informar endereço e, se preciso, os caminhos.
- Nada é gravado no `settings.json` além do necessário (0600), e caminhos
  customizados aparecem como "custom" na tela.

## Rodar local (desktop)

```bash
docker compose up -d --build     # http://localhost:8099
# ou sem Docker:
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
BATOCERA_CONTROL_DATA=$PWD/data BATOCERA_HOST=192.168.0.181 \
  .venv/bin/uvicorn main:app --app-dir app --host 127.0.0.1 --port 8099
```

1. Abra a app → **Conexão** → informe a senha atual da caixa (padrão
   `root`/`linux`, se nunca trocada) → **Instalar chave via senha**.
2. As telas Sistema/Configuração/Biblioteca passam a operar por chave.

Defina `CONTROL_TOKEN` para exigir token (`X-Control-Token`) em toda a API.
Sem token, use **só na LAN**.

## Testes

```bash
python3 -m unittest discover -s tests   # parsers (PKG/PFS0/SFO) + conf/redação
```

Integração foi testada contra a caixa real: descoberta completa, chave SSH,
redação de segredos, apply+backup+rollback de config, upload+install+rollback
RPCS3 (PKG sintético inválido → `staged-unverified`, esperado), Switch
(NSP sintético → cópia no `registered` do Eden → rollback limpo), fetch SMB
do DLC real do MK8 (install → detecção de já-instalado → rollback) e leitura
do header PFS0 real do update de 4,86 GB do MK8 (8 entries, tamanhos exatos).
O parser PFS0/HFS0 segue a spec do hactool (string table separada).

## Limitações honestas / próximos passos

- [ ] Testar com `.pkg` real do PS3 (só sintéticos foram usados):
  confirmar que o RPCS3 sai do `--installpkg` sem diálogo pendente em
  pacote válido. O fetch SMB foi testado com o DLC real do MK8
  (124 KB → Eden → rollback); o update de 4,86 GB só foi listado no scan.
- [ ] Otimização: quando o SMB é a própria caixa, extrair `.nca` on-box
  via SSH em vez de baixar+reenviar o arquivo inteiro.
- [ ] Aplicar resolução de verdade uma vez (testado só leitura + gravação
  de config): conferir comportamento na TV e o restart do ES.
- [ ] Fase 2: ligar/desligar patches do RPCS3 (`patch.yml` + `games.yml`)
  e `.pnach` do PCSX2 pela UI (hoje: inventário).
- [ ] Deploy no Talos: build/push da imagem, `deploy/talos/` (manifests
  prontos, **não aplicados**), registrar namespace no AppProject
  `apps`/ApplicationSet do homelab, rota `batocera.coisas.ovh`.
  SSO/Authentik fica pra depois das migrações, como no restante do lab.
- [ ] Trocar a senha padrão `linux` do SSH na caixa (a chave dispensa a senha).
