// Motor de la Calculadora: precio, cargos y margen con los cargos reales de ML
// que devuelve /calculadora/api/datos. Lo usan la Calculadora y Crear
// Publicaciones: un cambio acá se ve en las dos.
const valorEn = (tr, P) => (tr.filter(t => t.desde <= P).pop() || { valor: 0 }).valor;
// envío: tramos de ML por precio; por debajo del "gratis desde" lo paga el comprador salvo que marques lo contrario
function costoEnvio(P, C, envio) {
  const primero = (envio.find(t => t.valor) || { valor: 0 }).valor;
  if (P < C.umbral) return C.bajo ? (valorEn(envio, C.umbral) || primero) : 0;
  return valorEn(envio, P) || primero;
}
function cuenta(P, costo, mod, C, envio) {
  const fijo = valorEn(C.tramos, P);
  const env = costoEnvio(P, C, envio);
  const comision = P * mod.comision / 100, cuotas = P * mod.cuotas / 100, imp = P * C.imp / 100;
  const gan = P - comision - cuotas - imp - fijo - env - costo;
  return { P, comision, cuotas, imp, fijo, env, gan, margen: gan / P * 100, roi: costo ? gan / costo * 100 : null };
}
function precioPara(m, costo, mod, C, envio) {
  const r = (mod.comision + mod.cuotas + C.imp + m) / 100;
  if (r >= 1) return null;
  const cortes = [...new Set([0, ...C.tramos.map(t => t.desde), ...envio.map(t => t.desde), C.umbral])].sort((a, b) => a - b);
  let mejor = null;
  cortes.forEach((lo, i) => {
    const hi = cortes[i + 1] ?? Infinity, base = cuenta(Math.max(lo, 1), 0, mod, C, envio);
    const P = Math.ceil((costo + base.fijo + base.env) / (1 - r));
    if (P >= lo && P < hi) mejor = Math.min(mejor ?? P, P);
    else if (lo > 0 && cuenta(lo, costo, mod, C, envio).margen >= m) mejor = Math.min(mejor ?? lo, lo);
  });
  return mejor;
}

// Cargos tal como vienen de ML (sin las ediciones del panel de la Calculadora).
function cargosDe(D) {
  return {
    imp: (+D.iibb || 0) + (+D.percepcion_iva || 0),
    mods: D.modalidades.map(m => ({ nombre: m.nombre, clave: m.clave, comision: +m.comision || 0, cuotas: +m.cuotas || 0 })),
    tramos: D.tramos_fijo,
    envios: D.envios.map(e => e.tramos),
    umbral: +D.umbral || 0, bajo: !!D.envio_bajo_umbral,
  };
}
