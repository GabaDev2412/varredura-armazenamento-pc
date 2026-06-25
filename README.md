# 🔍 varredura-de-memoria

Ferramenta de linha de comando para analisar o uso de espaço em disco no macOS. Mostra visualmente onde está ocupando mais espaço, com barras de progresso, ícones por tipo de diretório e busca por nomes específicos.

## ✨ Funcionalidades

- **Varredura recursiva** do disco ou de qualquer diretório
- **Barras visuais** com código de cores (verde → amarelo → vermelho)
- **Deduplicação automática** de pai/filho para evitar dupla contagem
- **Tratamento correto de arquivos esparsos** (Docker, VMs) usando blocos reais em vez de tamanho lógico
- **Evita firmlinks do macOS** que causariam dupla contagem ao varrer `/`
- **Busca por nome** de diretório (venv, node_modules, etc.)

## ⚡ Requisitos

Apenas o [`uv`](https://docs.astral.sh/uv/getting-started/installation/). As dependências Python são instaladas automaticamente na primeira execução.

```bash
# Instalar uv (se não tiver)
curl -LsSf https://astral.sh/uv/install.sh | sh
```

As dependências do projeto são declaradas inline no script ([PEP 723](https://peps.python.org/pep-0723/)):

| Pacote | Versão | Uso |
|---|---|---|
| `rich` | ≥ 13.7.0 | Tabelas, barras e cores no terminal |
| `typer` | ≥ 0.12.0 | Interface de linha de comando |
| `humanize` | ≥ 4.9.0 | Tamanhos legíveis (GiB, MiB…) |

## 🚀 Uso

```bash
# Clonar
git clone https://github.com/gabrielllizard/varredura-de-memoria.git
cd varredura-de-memoria

# Rodar (uv instala as dependências automaticamente)
uv run varredura.py
```

## 📖 Comandos

### Varredura geral

```bash
uv run varredura.py                   # varre o home (~)
uv run varredura.py /                 # varre o disco inteiro
uv run varredura.py ~/Downloads       # varre um diretório específico
```

### Opções

```bash
--top,   -n  INT    Quantidade de diretórios a exibir       [padrão: 20]
--depth, -d  INT    Profundidade da varredura               [padrão: 3]
--min,   -m  TEXT   Tamanho mínimo para exibir (ex: 500MB)  [padrão: 10MB]
--sort-files, -f    Ordena por número de arquivos (padrão: tamanho)
--no-dedup          Mostra pais e filhos sem remover sobreposição
```

### Busca por nome de diretório

```bash
# Atalho para os mais comuns
uv run varredura.py / --find-dev
# Busca: venv, .venv, node_modules, .node_modules

# Busca personalizada
uv run varredura.py / --find venv
uv run varredura.py / --find "venv,.git,__pycache__,DerivedData"

# Filtrar por tamanho mínimo
uv run varredura.py / --find-dev --min 100MB
```

### Exemplos práticos

```bash
# Ver o que mais ocupa no disco inteiro
uv run varredura.py / --top 30

# Furar em um diretório suspeito
uv run varredura.py ~/Library --depth 4

# Encontrar todos os ambientes Python e node_modules
uv run varredura.py / --find-dev

# Ver os 50 maiores com mais granularidade
uv run varredura.py ~ --top 50 --depth 5 --min 50MB
```

## 🧠 Como funciona

### Firmlinks do macOS
No macOS Catalina+, o disco é dividido em dois volumes APFS: o volume de sistema (somente leitura) e o volume de dados. O sistema cria *firmlinks* que fazem `/Users`, `/Applications` e `/Library` aparecerem em ambos. Ao varrer `/`, a ferramenta ignora `/System/Volumes` para evitar dupla contagem.

### Arquivos esparsos
Arquivos como `Docker.raw` ou imagens de VM podem ter um tamanho lógico muito maior que o espaço real alocado. A ferramenta usa `st_blocks * 512` (como o comando `du`) em vez de `st_size` (como `ls -l`) para reportar o uso real em disco.

### Deduplicação pai/filho
Ao varrer em profundidade, `/Users`, `~/` e `~/Library` seriam todos listados, contando os mesmos dados três vezes. A ferramenta remove automaticamente os diretórios ancestrais quando seus filhos já aparecem na lista — mostrando apenas os mais específicos.

## 📊 Exemplo de saída

```
╭──────────────────────────────────────────╮
│  🔍  Varredura de Espaço em Disco        │
│  Caminho: /   Profundidade: 3   Top: 20  │
╰──────────────────────────────────────────╯

╭──────────────────────── 💾  Disco ────────────────────────╮
│  █████████████████████████████░░░░░░░  72.0% usado        │
│  Total :   228.3 GiB                                      │
│  Usado :   165.0 GiB                                      │
│  Livre :    63.0 GiB                                      │
╰───────────────────────────────────────────────────────────╯

  🗂️  Top 20 Diretórios por Tamanho

  #   Diretório                          Tamanho    Arquivos   Proporção
  1   /Volumes/SSD_EXT/lm_studio         45.8 GiB       77    ██████████ 100%
  2   ~/Library/Application Support      30.3 GiB  186,626    ████████░░  66%
  3   ~/.npm/_cacache                     4.9 GiB   14,652    ███░░░░░░░  11%
  ...
```

## 🗑️ Caches seguros para apagar

Comandos identificados como seguros (tudo se regenera automaticamente):

```bash
npm cache clean --force          # cache do npm       (~4-5 GiB)
rm -rf ~/.npm/_npx               # cache do npx       (~1-2 GiB)
uv cache clean                   # cache do uv        (~2-3 GiB)
rm -rf ~/.gradle/caches          # cache do Gradle    (~3-4 GiB)
rm -rf ~/.cache/uv               # alternativa ao uv cache clean
xcrun simctl delete unavailable  # simuladores iOS obsoletos
```

## 📄 Licença

MIT
