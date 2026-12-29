"""Pedidos prontos: aparecem no menu do conector na IA e como exemplos em Conectar IA."""

PROMPTS = {
    "analisar_operacoes": (
        "Analisar minhas operações",
        "Analise minhas operações dos últimos 90 dias. Quais são meus padrões positivos e "
        "negativos, e o que eu devo fazer mais e parar de fazer?",
    ),
    "relatorio_do_mes": (
        "Relatório do mês",
        "Faça um relatório do meu mês atual e compare com o mês anterior.",
    ),
    "melhores_e_piores": (
        "Melhores e piores operações",
        "Mostre minhas 5 melhores e 5 piores operações e o que elas têm em comum.",
    ),
    "registrar_operacao": (
        "Registrar uma operação",
        "Quero registrar uma operação que acabei de fazer. Pergunte o que precisar.",
    ),
    "completar_detalhes": (
        "Completar operações",
        "Quais operações estão com detalhes faltando? Me ajude a completar uma por uma.",
    ),
}


def listar() -> list[dict]:
    return [
        {"name": nome, "title": t, "description": texto} for nome, (t, texto) in PROMPTS.items()
    ]


def obter(nome: str) -> dict:
    titulo, texto = PROMPTS[nome]
    return {
        "description": titulo,
        "messages": [{"role": "user", "content": {"type": "text", "text": texto}}],
    }
