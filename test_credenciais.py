import os
import subprocess
import sys
import unittest
from pathlib import Path

CREDENCIAIS = ("APP_KEY_ORIGEM", "APP_SECRET_ORIGEM", "APP_KEY_DESTINO", "APP_SECRET_DESTINO")


def importar_app(env):
    return subprocess.run(
        [sys.executable, "-c", "import app"],
        cwd=Path(__file__).parent, env=env, capture_output=True, text=True, timeout=60,
    )


class CredenciaisTests(unittest.TestCase):
    def ambiente(self, **extra):
        env = {k: v for k, v in os.environ.items() if k not in CREDENCIAIS}
        env["ATIVA_QUEUE_ENABLED"] = "0"
        env.update(extra)
        return env

    def test_sem_credencial_o_servico_nao_sobe(self):
        r = importar_app(self.ambiente())
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("APP_KEY_ORIGEM nao configurada", r.stderr)

    def test_credencial_vazia_tambem_e_recusada(self):
        valores = {n: "x" for n in CREDENCIAIS}
        valores["APP_SECRET_DESTINO"] = "  "
        r = importar_app(self.ambiente(**valores))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("APP_SECRET_DESTINO nao configurada", r.stderr)

    def test_com_as_quatro_credenciais_o_servico_sobe(self):
        r = importar_app(self.ambiente(**{n: "teste" for n in CREDENCIAIS}))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_nenhum_segredo_no_codigo(self):
        texto = (Path(__file__).parent / "app.py").read_text(encoding="utf-8")
        for nome in CREDENCIAIS:
            self.assertNotRegex(texto, rf'environ\.get\(\s*"{nome}"\s*,\s*"[^"]+"')


if __name__ == "__main__":
    unittest.main()
