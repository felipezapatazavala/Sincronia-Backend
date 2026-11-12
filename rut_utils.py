from typing import Literal


def limpiar_rut(rut: str) -> tuple[str, str]:
    """Extrae cuerpo numérico y dígito verificador en mayúscula."""
    limpio = "".join(c for c in rut.upper() if c in "0123456789K")
    if len(limpio) < 2:
        return "", ""
    return limpio[:-1], limpio[-1]


def calcular_dv(cuerpo: str) -> str:
    """Calcula el dígito verificador chileno mediante Módulo 11."""
    suma = 0
    multiplicador = 2
    for digito in reversed(cuerpo):
        suma += int(digito) * multiplicador
        multiplicador = 2 if multiplicador == 7 else multiplicador + 1

    resto = 11 - (suma % 11)
    if resto == 11:
        return "0"
    if resto == 10:
        return "K"
    return str(resto)


def es_rut_valido(rut: str) -> bool:
    """Valida formato, rango y dígito verificador Módulo 11 de un RUT chileno."""
    cuerpo, dv = limpiar_rut(rut)
    if not cuerpo or not dv or not cuerpo.isdigit():
        return False
    if len(cuerpo) < 6 or len(cuerpo) > 9 or int(cuerpo) <= 0:
        return False
    return calcular_dv(cuerpo) == dv


def formatear_rut_api(rut: str) -> str:
    """Retorna el RUT normalizado sin puntos y con guión (ej: 12345678-9)."""
    cuerpo, dv = limpiar_rut(rut)
    if not cuerpo or not dv:
        return rut.strip()
    return f"{int(cuerpo)}-{dv}"


def formatear_rut_visual(rut: str) -> str:
    """Retorna el RUT formateado con puntos y guión (ej: 12.345.678-9)."""
    cuerpo, dv = limpiar_rut(rut)
    if not cuerpo or not dv:
        return rut.strip()
    cuerpo_num = str(int(cuerpo))
    partes = []
    while cuerpo_num:
        partes.append(cuerpo_num[-3:])
        cuerpo_num = cuerpo_num[:-3]
    return f"{'.'.join(reversed(partes))}-{dv}"


def calcular_montos_bhe(
    monto: int,
    tipo_monto: Literal["bruto", "liquido"] = "bruto",
    tasa_retencion: float = 0.1525,
) -> tuple[int, int, int]:
    """Retorna (monto_bruto, retencion_sii, monto_liquido) redondeados a pesos chilenos."""
    if monto <= 0:
        raise ValueError("El monto debe ser mayor a 0.")
    if not (0.0 <= tasa_retencion < 1.0):
        raise ValueError("La tasa de retención debe estar entre 0 y 1.")

    if tipo_monto == "liquido":
        monto_liquido = monto
        monto_bruto = round(monto_liquido / (1.0 - tasa_retencion))
        retencion = max(0, monto_bruto - monto_liquido)
        return monto_bruto, retencion, monto_liquido

    monto_bruto = monto
    retencion = round(monto_bruto * tasa_retencion)
    monto_liquido = max(0, monto_bruto - retencion)
    return monto_bruto, retencion, monto_liquido
