# TER-13 — Integração SSH em homologação

O botão **Abrir SSH** aparece nas conexões `ssh` quando `LAUNCHER_ENABLED=true`.
O painel permanece HTTP. Somente o serviço SSH dedicado entrega credenciais ao
Launcher; o navegador recebe um ticket opaco com 60 segundos de validade.

Fluxo: sessão + CSRF → ticket vinculado à sessão/dispositivo/conexão →
`dbatools://launch/<ticket>` → inspeção pelo SSH → confirmação local do destino →
resgate único → cofre Fernet existente → pipe local → PuTTY.

O ticket guarda apenas hash no PostgreSQL. Logout, expiração, desativação do
usuário, alteração de `auth_version`, revogação do dispositivo e edição/arquivamento
de cliente, ambiente, credencial ou conexão bloqueiam o resgate. Em concorrência,
só uma transação consome o ticket. Falha de transmissão após commit exige novo
clique; nunca se reutiliza ticket consumido. Não existe endpoint HTTP de resgate.
Cada dispositivo admite no máximo 10 tickets pendentes válidos; aguardar a
expiração permite nova emissão. Planejar retenção/limpeza das tabelas de tickets
e auditoria conforme política operacional, sem remover registros de catálogo.
A autorização mantém a regra existente do catálogo compartilhado entre membros
autenticados; não cria perfis/RBAC. O dispositivo pertence a um único usuário web. Aprovações/revogações por console
são auditadas como `*.operator` com ator web nulo; não são atribuídas falsamente
ao analista. Correlacionar o dispositivo e horário com o registro operacional
do administrador da VM. Resgates e revogação pelo Launcher registram o usuário web.

## Limites e decisões de segurança

- HTTP ainda expõe cookies, página, cadastros e o endpoint legado de revelar
  credenciais, quando sua exceção HTTP estiver habilitada. O canal SSH não corrige
  esses riscos. A confirmação local deve ser conferida com atenção.
- Pareamento não é aprovado por conteúdo recebido via HTTP. O Launcher exporta
  uma solicitação **pública**; operador confiável confere identidade do analista e
  fingerprint da solicitação por canal corporativo confiável e aprova por CLI HML.
  O perfil aprovado deve ser entregue pelo mesmo canal. Nunca divulgar chave
  privada. Essa aprovação inicial evita que uma sessão HTTP interceptada autorize
  silenciosamente um dispositivo do atacante.
- Cada usuário Windows possui chave privada e perfil em `%LOCALAPPDATA%\DBA-TOOLS
  Launcher\pairing.dpapi`, cifrados com DPAPI do usuário (não da máquina). As
  credenciais dos clientes não são persistidas. Usuários Windows distintos fazem
  seu próprio pareamento e registro HKCU de `dbatools://`, mesmo usando o mesmo EXE.
- Serviço HML usa OpenSSH com conta `root` **somente dentro do container dedicado**,
  `PermitRootLogin forced-commands-only`, senha/PTY/SFTP/forwarding/rc desabilitados.
  A única chave aceita vem do banco e recebe comando fixo. O processo precisa ler
  o cofre existente, cujos arquivos exigem mesmo UID e modo 0600/0700. Não há acesso
  ao socket Docker, serviço SSH administrativo ou volumes de produção.
- Volume Fernet existente é reutilizado sem copiar a chave. Ele permanece RW porque
  a rotina existente utiliza lock local; o resgate exige chave já existente e não
  provisiona outra. Chave SSH do broker possui volume próprio, montado somente
  leitura em execução; ausência dela impede startup, sem rotação automática.
- PuTTY integrado não recebe `-hostkey` nem fingerprint cadastrada. Exibe alerta
  nativo no primeiro acesso e divergência; decisão/cache pertencem ao usuário
  Windows. Nunca automatizar aceitação, apagar cache ou responder ao alerta.
  Logging e chaves manuais em Default Settings são recusados pelo Launcher.
- Senhas são codificadas em UTF-8, sem normalização: espaços, aspas, `$`, `!`, `ç` e
  demais Unicode são preservados. NUL, CR/LF, Unicode inválido, senha vazia ou acima
  de 4094 bytes são recusados explicitamente (pipe de 4096 bytes). Não há fallback
  de codificação nem truncamento. Compatibilidade final depende do servidor SSH e
  PuTTY Windows; testar Unicode na homologação. O laboratório antigo continua ASCII.
- Python/Tk/PuTTY mantêm cópias em memória. Não se promete zeroização ou proteção
  contra administrador/malware, dumps e paginação no Windows.

## 1. Pré-requisitos HML e publicação manual

Executar somente após revisão e deploy manual do commit aprovado para HML. Nenhum
comando deste documento foi executado na VM durante a implementação.

Confirmar backup restaurável do PostgreSQL e do volume Fernet conforme
[postgresql.md](postgresql.md) e o procedimento de migrations do workflow HML.
A migration aditiva `0004_launcher` cria `launcher_devices` e `launcher_tickets`.
Não há importação de JSON ou alteração das credenciais existentes.

No arquivo HML existente (permissões 0600), configurar pelo editor seguro:

```dotenv
LAUNCHER_ENABLED=true
```

Preservar `DATABASE_URL`, `AUTH_ENABLED`, `AUTH_SESSION_KEY`, `CSRF_ENABLED`,
`CONNECTIONS_ENABLED`, `CREDENTIAL_KEYS` se já usado e demais valores. Não imprimir
`.env` ou `docker inspect` completo. O deploy manual HML deve aplicar migrations e
recriar a aplicação com a nova variável. Não modificar arquivos/workflows de produção.

Conferência somente leitura após o deploy:

```sh
docker exec analise-ambiente-hml python -m alembic current
docker inspect --format '{{.State.Health.Status}}' analise-ambiente-hml
```

Esperado `0004_launcher (head)` e `healthy`. Caso seu processo de deploy não aplique
migrations, **parar** e utilizar o procedimento aprovado de backup+migration HML;
não iniciar broker com schema antigo.

## 2. Construir o serviço do mesmo código HML

No checkout do commit aprovado, em `/home/modelo/DBA-TOOLS-HML` ou diretório de
checkout separado, definir apenas variáveis operacionais (sem senhas):

```sh
export HML_ENV_FILE=/home/modelo/DBA-TOOLS-HML/.env
export HML_BIND_IP=10.40.0.17
export APP_IMAGE="$(docker inspect --format '{{.Config.Image}}' analise-ambiente-hml)"
case "$APP_IMAGE" in *@sha256:*) ;; *) echo 'Exige imagem HML por digest'; exit 1 ;; esac
export HML_LAUNCHER_IMAGE=dba-tools-launcher-hml:ter13-approved
# Usar uma tag nova por atualização; anotar digest e commit do checkout.
docker build --build-arg APP_IMAGE="$APP_IMAGE" \
  -f infrastructure/launcher/Dockerfile -t "$HML_LAUNCHER_IMAGE" .
```

O Dockerfile do broker deriva da imagem imutável da aplicação HML. O código do
checkout para os arquivos `infrastructure/launcher` deve corresponder ao mesmo
commit dessa imagem. OpenSSH é instalado somente na imagem do broker, sem mudar
sshd da VM. O aviso de build sobre ARG sem valor padrão é intencional: fornecer
`APP_IMAGE` explicitamente é obrigatório.

Verificar dependências e porta; não criar outra rede/volume Fernet por engano:

```sh
test -f "$HML_ENV_FILE"
case "$HML_ENV_FILE" in /*) ;; *) exit 1 ;; esac
docker network inspect dba_tools_hml --format '{{.Name}}'
docker volume inspect dba_tools_hml_vault --format '{{.Name}}'
ss -ltn 'sport = :2222'
```

Se a porta estiver ocupada, parar e revisar o mapeamento antes de continuar.

## 3. Provisionar chave SSH persistente e firewall

Criar somente o volume exclusivo do broker. A chave privada fica nele; nunca no Git:

```sh
docker volume create dba_tools_hml_launcher_hostkeys
docker run --rm --entrypoint /bin/sh \
  -v dba_tools_hml_launcher_hostkeys:/hostkeys "$HML_LAUNCHER_IMAGE" -c \
  'umask 077; if [ -e /hostkeys/ssh_host_ed25519_key ]; then echo "Chave existente preservada"; else ssh-keygen -q -t ed25519 -N "" -f /hostkeys/ssh_host_ed25519_key; fi'
```

Restringir TCP/2222 à rede/equipamentos dos analistas antes de iniciar. O bind no IP
interno não substitui firewall; Docker pode contornar regras UFW tradicionais.
Exemplo para Docker com backend iptables e chain DOCKER-USER existente: substituir
o CIDR pela rede realmente autorizada. Não executar com placeholders.

```sh
export ANALYST_CIDR=10.40.0.0/24
sudo iptables -S DOCKER-USER
sudo iptables -N DBATOOLS_HML_SSH
sudo iptables -A DBATOOLS_HML_SSH -s "$ANALYST_CIDR" -j ACCEPT
sudo iptables -A DBATOOLS_HML_SSH -j DROP
sudo iptables -I DOCKER-USER 1 -p tcp \
  -m conntrack --ctdir ORIGINAL --ctorigdst "$HML_BIND_IP" --ctorigdstport 2222 \
  -j DBATOOLS_HML_SSH
```

Não repetir `-N`/`-A` se a chain já existir: conferir `iptables -S DBATOOLS_HML_SSH`
e reutilizar as regras. Persistir pela ferramenta de firewall da VM e validar
após reboot. Se Docker usa nftables sem DOCKER-USER, o administrador deve instalar
a regra equivalente para o destino/porta originais; não omitir a restrição. Não
abrir TCP/2222 na Internet. Essas regras não atingem 22, 8590 ou 8591.

## 4. Validar e iniciar somente o broker

```sh
docker compose -f compose.launcher.homologation.yml config --quiet
docker compose -f compose.launcher.homologation.yml up -d --no-deps launcher-ssh
docker inspect --format '{{.State.Health.Status}}' dba-tools-launcher-hml
docker exec dba-tools-launcher-hml /usr/sbin/sshd -t
```

Projeto independente `dba-tools-launcher-hml`, porta interna/externa 2222, rede
`dba_tools_hml`, sem publicar PostgreSQL. CPU 0,5 / RAM 256 MiB / 64 processos.
Ajustar somente após observar uso. O volume externo Fernet e o volume de host keys
não são removidos por `up`; nunca usar prune ou `down -v`. O host SSH administrativo
continua intacto. Healthcheck valida configuração/chave; homologar também resgate.

## 5. Atualizar Launcher e parear cada usuário Windows

No Windows com Python 3.12 x64/Tkinter, a partir do checkout aprovado:

```powershell
powershell -NoProfile -File .\launcher\build-windows.ps1
```

O build executa `test_launcher*.py`, inclusive IPC e DPAPI reais no Windows, e gera
`dist/DBA-TOOLS-Launcher-windows-x64.zip`. Preservar/remover manualmente ZIP anterior
antes de repetir. Extrair toda a pasta em instalação local estável. Cada analista
executa o mesmo EXE com **seu próprio usuário Windows**, configura PuTTY
`C:\Banco\putty.exe`, salva caminhos e registra `dbatools://` no seu HKCU.
Não executar como outro usuário/admin para configurar um analista.

Em **Parear com HML → Exportar solicitação**, salvar `launcher-request.json`.
Enviar somente esse arquivo público ao operador; conferir a fingerprint exibida
por um canal confiável. O operador confirma o usuário WEB associado, inclusive
quando seu nome difere do login Windows. Não compartilhar contas web entre analistas.

No console HML confiável, obter chave pública do broker (nunca a privada):

```sh
umask 077
docker exec dba-tools-launcher-hml cat /hostkeys/ssh_host_ed25519_key.pub > launcher-host.pub
# Copiar o request público recebido para o container dedicado.
docker cp launcher-request.json dba-tools-launcher-hml:/run/launcher-request.json
docker cp launcher-host.pub dba-tools-launcher-hml:/run/launcher-host.pub
# Antes de aprovar, comparar esta fingerprint com a exibida no Launcher,
# por canal confiável. A solicitação é pública, não contém segredo.
python3 -c 'import json; print(json.load(open("launcher-request.json"))["public_key"])' | ssh-keygen -lf -
# Substituir o usuário web e o nome descritivo do dispositivo.
docker exec dba-tools-launcher-hml /usr/local/bin/launcher-broker admin pair \
  --user analista --name 'WS2019 - analista' \
  --request /run/launcher-request.json --host "$HML_BIND_IP" --port 2222 \
  --host-public-key /run/launcher-host.pub > launcher-profile.json
```

O perfil é público, não contém senha ou chave privada. Entregar por canal confiável
para **Importar perfil aprovado** no mesmo usuário Windows que exportou a solicitação.
O perfil só é aceito se corresponder à chave e ao identificador pendentes nesse
usuário. Não importar perfil entregue apenas pela página HTTP. A chave do serviço
HML não será reaprendida automaticamente em caso de divergência.

Pareamento persiste após fechar navegador, Launcher, reboot e atualização do EXE.
Não apagar `%LOCALAPPDATA%\DBA-TOOLS Launcher`. Outra conta Windows não consegue
usar o arquivo DPAPI copiado. Perda do perfil exige revogar e refazer o pareamento.

## 6. Revogar, refazer, atualizar e recuperar

O próprio analista pode usar **Parear com HML → Revogar pareamento**. A confirmação
só aparece após resposta do servidor. Se estiver offline, nada é apresentado como
revogado. Alternativa administrativa no console HML:

```sh
docker exec dba-tools-launcher-hml /usr/local/bin/launcher-broker admin revoke UUID_DO_DISPOSITIVO
```

Depois exportar nova solicitação e aprovar/importar novo perfil. Alteração de senha
web/auth_version também bloqueia dispositivos anteriores; o operador deve revogá-los
e aprovar novos. Não reutilizar chave pública revogada: gerar solicitação nova.
Ao substituir perfil sem revogar o anterior, o operador deve revogar o dispositivo
antigo explicitamente; importar arquivo local não apaga autorização no servidor.

Atualizações: construir nova tag do broker a partir do novo digest HML e executar
`up -d --no-deps launcher-ssh` apenas neste Compose. Backup deve incluir PostgreSQL,
volume Fernet e `dba_tools_hml_launcher_hostkeys`, cifrados em armazenamento restrito.
Restaurar a mesma chave SSH; rotação exige distribuir novo perfil confiável a cada
Launcher. Nunca imprimir chaves privadas ou copiar para tickets do Linear.

Rollback: desabilitar `LAUNCHER_ENABLED` em HML e, se necessário, parar somente
`launcher-ssh` neste Compose. Voltar para imagem anterior compatível com schema;
não fazer downgrade automático nem apagar tabelas/volumes. Para invalidar tickets
após restauração antiga, revogar pareamentos antes de reabrir o serviço.

## 7. Homologação ponta a ponta

1. Dois usuários Windows distintos no WS2019: pareamentos diferentes vinculados
   aos respectivos usuários web; reiniciar Launcher/Windows e conferir persistência.
2. Usuário autenticado seleciona uma conexão SSH e **Abrir SSH**, escolhe seu
   dispositivo e confirma o destino no Launcher, sem redigitar usuário/senha.
3. Servidor novo: alerta nativo PuTTY antes da autenticação; cancelar não autentica.
   Confirmar identidade por procedimento operacional. Próximo acesso usa cache.
4. Servidor com chave divergente: alerta; nunca aceitar automaticamente. Chave HML
   divergente deve impedir resgate antes de qualquer resposta com senha.
5. Confirmar shell remoto com `whoami`. Testar senha com espaços/aspas/metacaracteres
   e senha Unicode de laboratório. Não registrar senhas em capturas ou comandos.
6. Senha incorreta, servidor indisponível, ticket expirado, logout, usuário desativado,
   dispositivo revogado e conexão arquivada: erro claro, sem fallback para senha em argv.
7. Tentativas simultâneas e replay do mesmo ticket: um único resgate. Não registrar
   valor de ticket nas evidências. Modificar conexão entre inspeção e confirmação
   deve exigir novo ticket.
8. Inspecionar CommandLine do PuTTY: somente host/porta/usuário e nome de pipe,
   nunca senha. Conferir ausência de arquivos de senha/logs. Testar limpar handles
   em cancelamento/timeout e impedir leitor de pipe com PID diferente.
9. Confirmar Análise de Ambiente, Monitor, SQL/PDF, cadastros e demo antigo.

## Verificações locais reproduzíveis

```sh
python -m unittest discover -s tests -v
python -m compileall -q app launcher tests alembic
node --check app/static/connections.js
git diff --check
docker build -t dba-tools-web:ter13-integration .
docker build --build-arg APP_IMAGE=dba-tools-web:ter13-integration \
  -f infrastructure/launcher/Dockerfile -t dba-tools-launcher:ter13-test .
python tests/integration/launcher_ssh_smoke.py dba-tools-launcher:ter13-test
# Com Playwright/axe-core disponíveis em NODE_PATH:
python tests/browser/run_connections.py --launcher
```

O smoke requer dependências do backend + Paramiko e acesso ao Docker local. Cria
containers descartáveis para preparar permissões dos arquivos sintéticos e
executar o broker com porta aleatória em 127.0.0.1. Remove somente seus containers. Testa OpenSSH real, UTF-8, replay,
concorrência, chave HML incorreta, comando forçado, bloqueio de forwarding/PTY,
revogação e logs. Os testes de
backend também aceitam o PostgreSQL privado de testes já suportado pelo projeto
(`TER2_TEST_POSTGRES_URL`, somente socket em `/tmp/ter2-pg-*`). Não apontar para HML.

A integração Windows/DPAPI/PuTTY completa continua pendente de homologação real;
a validação anterior confirmou o named pipe no WS2019/PuTTY 0.83.
