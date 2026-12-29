from django import template

from mcp_server import acesso

register = template.Library()

register.simple_tag(acesso.promocao_ativa, name="conector_em_promocao")
register.simple_tag(acesso.planos_com_acesso, name="planos_do_conector")
