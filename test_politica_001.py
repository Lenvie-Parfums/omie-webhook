import os
os.environ['ATIVA_QUEUE_ENABLED']='0'
for _nome in ("APP_KEY_ORIGEM", "APP_SECRET_ORIGEM", "APP_KEY_DESTINO", "APP_SECRET_DESTINO"):
    os.environ.setdefault(_nome, "teste-" + _nome.lower())
import unittest
from unittest.mock import patch
import app

class Politica001Tests(unittest.TestCase):
    def run_transfer(self,policy):
        source={'cabecalho':{'codigo_pedido':123,'numero_pedido':'1001','codigo_cliente':55,'etapa':'00'},'det':[{'produto':{'codigo':'SKU'}}]}
        customer={'estado':'ES','nome_fantasia':'Cliente teste'}
        with patch.object(app,'chamar_omie',return_value=source) as omie, patch.object(app,'consultar_cliente_origem',return_value=customer), patch.object(app,'cliente_excluido',return_value=None), patch.object(app,'pedido_existente_na_ativa',return_value=None), patch.object(app,'bridge',return_value=policy), patch.object(app,'preparar_dados_destino') as prepare, patch.object(app,'espelhar_cliente_destino') as client:
            audit={};result=app._transferir_pedido_omie(123,audit)
            self.assertEqual(omie.call_count,1)
            prepare.assert_not_called();client.assert_not_called()
            return result,audit
    def test_previous_creation_or_manual_decision_stops_before_any_destination_write(self):
        result,audit=self.run_transfer({'allow_create':False,'keep_source':True,'detail':'Seguir pela 001.'})
        self.assertEqual(result,'seguir_001');self.assertEqual(audit['detail'],'Seguir pela 001.')
    def test_decision_changed_during_processing_is_checked_again_before_inclusion(self):
        source={'cabecalho':{'codigo_pedido':123,'numero_pedido':'1001','codigo_cliente':55,'etapa':'00'},'det':[{'produto':{'codigo':'SKU'}}]}
        with patch.object(app,'chamar_omie',return_value=source) as omie, patch.object(app,'consultar_cliente_origem',return_value={'estado':'ES'}), patch.object(app,'cliente_excluido',return_value=None), patch.object(app,'pedido_existente_na_ativa',return_value=None), patch.object(app,'bridge',side_effect=[{'allow_create':True},{'allow_create':False,'keep_source':True,'detail':'Decidido pela 001.'}]), patch.object(app,'preparar_dados_destino'), patch.object(app,'espelhar_cliente_destino',return_value=55), patch.object(app,'resolver_produto_ativa',return_value=77):
            result=app._transferir_pedido_omie(123,{})
            self.assertEqual(result,'seguir_001');self.assertEqual(omie.call_count,1)

    def test_unavailable_policy_fails_closed(self):
        result,audit=self.run_transfer(None)
        self.assertEqual(result,'erro');self.assertIn('Nenhum pedido foi criado',audit['detail'])

if __name__=='__main__':unittest.main()
