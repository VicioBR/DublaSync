# Regras de trabalho

1. Sempre que o usuário pedir alguma coisa, antes de qualquer mudança (inclusive no código), informar o que foi entendido e quais alterações serão feitas, pedir permissão explícita e aguardar a resposta do usuário.
2. Em caso de dúvida, apresentar ao usuário a interpretação do pedido e pedir esclarecimento antes de prosseguir.
3. Não alterar a lógica existente do código.
4. Não gerar, compilar, recompilar nem atualizar executáveis sem autorização explícita do usuário. Pedidos de alteração no código ou de teste não autorizam a geração de executáveis.
5. Usar sempre o Python do venv do projeto (`.\\venv\\Scripts\\python.exe`) e as versões das dependências definidas no `requirements.txt` para executar, testar e compilar. Não usar o Python global para essas tarefas.
6. Toda correção de bug deve incluir um teste automatizado de regressão que reproduza a condição real que causou a falha. Confirmar que o teste falha com o bug presente e passa após a correção. Manter o teste na suíte do projeto para detectar o retorno do problema e executá-lo, junto aos testes relacionados, pelo venv do projeto. Verificações manuais ou temporárias não substituem esse teste.
7. Faça uma análise completa do projeto e gere um Repo map e Code Knowledge Graph for AI Agents. Também adicione um AGENTS.md referenciando esses arquivos, e uma instrução explícita para que toda alteração no código reflita em uma alteração também no mapa, caso seja necessário. O objetivo aqui é acelerar o discovery de agentes de IA trabalhando no projeto e economizar tokens durante essa etapa. Também adiciona instrução de que todo commit deve ser feito no padrão conventional commits em inglês

8. Aplique quebras, deslocamentos e todos os demais ajustes de sincronização exclusivamente à faixa Dublagem ajustada. Preserve sempre o Áudio original intacto e use essa faixa apenas como referência para escuta e comparação.

## Navegação para agentes

- Leia [REPO_MAP.md](REPO_MAP.md) para identificar os módulos relevantes antes de pesquisar o projeto inteiro.
- Consulte [CODE_KNOWLEDGE_GRAPH.json](CODE_KNOWLEDGE_GRAPH.json) por caminho ou símbolo para localizar definições, importações, heranças, referências estáticas e conexões Qt. O grafo não substitui a conferência do código nem resolve todos os fluxos dinâmicos.
- Toda alteração no código deve refletir também nos mapas quando afetar conteúdo indexado, caminhos, símbolos, dependências, linhas ou fluxos documentados. Atualize o gerador se a arquitetura ou os pontos de entrada mudarem e regenere ambos os arquivos com `.\venv\Scripts\python.exe scripts\generate_repo_map.py`.
- Antes de concluir uma alteração, verifique a atualização dos índices com `.\venv\Scripts\python.exe scripts\generate_repo_map.py --check`.
- Todo commit deve seguir Conventional Commits, com tipo, escopo opcional e descrição em inglês, por exemplo: `fix(batch): save projects with a json extension` ou `docs(architecture): update repository maps`. Essa regra não autoriza criar commits sem solicitação do usuário.

