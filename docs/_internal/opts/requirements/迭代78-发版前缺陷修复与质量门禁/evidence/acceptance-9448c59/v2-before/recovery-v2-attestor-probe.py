"""Offline synthetic probe; imports unmodified candidate code; no account/network."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import backtrader as bt
import pandas as pd
from bt_api_py.service_recovery import create_service_recovery_facade
from bt_api_execution.service_recovery import _validate_recovery_event_context, ServiceExecutionRecoveryError
from backtrader.brokers.btapibroker.service_recovery_attestation import BacktraderServiceRecoveryAttestor
from backtrader.brokers.btapibroker._service_execution_recovery import _local_strategy_position_key_ref, _strategy_position_owner_payload

class Client:
    def query_recovery_snapshot(self): raise AssertionError('network forbidden')
    def query_recovery_events_after(self,*args): raise AssertionError('network forbidden')

with TemporaryDirectory(prefix='i78-v2-') as temp:
    c=bt.Cerebro(stdstats=False)
    frame=pd.DataFrame({'open':[5.,6.], 'high':[5.,6.], 'low':[5.,6.], 'close':[5.,6.], 'volume':[1.,1.]}, index=pd.to_datetime(['2026-01-02','2026-01-03']))
    c.adddata(bt.feeds.PandasData(dataname=frame),name='feed1')
    c.addstrategy(bt.Strategy)
    strategy=c.run()[0]
    order=bt.BuyOrder(owner=strategy,data=strategy.data,size=2,tradeid=7)
    assert isinstance(order, bt.Order) and order.owner is strategy and order.data._name=='feed1'
    attestor=BacktraderServiceRecoveryAttestor()
    facade=create_service_recovery_facade(Path(temp)/'recovery.sqlite',attestor=attestor)
    try:
        flow=facade.create_flow(client=Client(),event_version=2,require_owner_baseline=False,read_failure_code=lambda _: 'READ_ERROR')
        namespace=facade.create_namespace(account_ref='account1',strategy_ref='strategy1',logical_run_id='run1')
        flow.bind(namespace)
        flow.acquire_consumer_lease('owner-token')
        coverage={'account_key':'account-key','owner_kind':'STRATEGY','owner_ref':'strategy1','scope_directory_revision':'revision1','journal_generation':'a'*32,'first_sequence':None,'last_sequence':None,'high_water_sequence':0,'complete':True,'source':'EXECUTION_SQLITE_JOURNAL','freshness':'DURABLE_CUT_NOT_PROVIDER_LIVE','scope_semantics':'DURABLE_STRATEGY_SCOPE_NO_RUN_ISOLATION'}
        snapshot={'view':'RECOVERY_SNAPSHOT','version':1,'coverage':coverage,'orders':[]}
        baseline={'account_key':'account-key','account_ref':'account1','strategy_ref':'strategy1','scope_directory_revision':'revision1','journal_generation':'a'*32,'baseline_execution_cursor':0,'current_execution_cursor':0,'positions':{},'cash_by_currency':{'USD':'100'},'position_costs':{},'financial_available':True,'cost_basis_complete':True}
        facade._journal.install_recovery_baseline(namespace,snapshot,baseline,owner_token='owner-token')
        facade._journal.install_strategy_genesis(namespace,{'baseline_cursor':0,'journal_generation':'a'*32,'scope_directory_revision':'revision1','trade_ledger_empty':True},owner_token='owner-token')
        payload={'intent_id':'intent1','signal_id':'signal1','instrument':'X','side':'BUY','position_effect':'OPEN','order_type':'MARKET','quantity':'2','price':None,'time_in_force':'FOK','reduce_only':False,'metadata_version':'v1','deadline_ns':None,'tags':{}}
        quote={'source_ref':'quote1','generation':'generation1','cursor':2,'instrument':'X','as_of_ns':10,'data_name':'feed1','bar_index':1,'datetime_hex':(1.).hex()}
        context={'feed':{'data_name':'feed1','instrument':'X','feed_class':'backtrader.feeds.pandafeed.PandasData','feed_name':'feed1','dataname':None,'timeframe':5,'compression':1,'timezone':None}, 'decision':{'bar_index':1,'datetime_hex':(1.).hex()}, 'comminfo':{'class_module':'backtrader.comminfo','class_name':'CommInfoBase','params':{'commission':'0','mult':'1','margin':None,'commtype':0,'stocklike':True,'percabs':True,'interest':'0','interest_long':False,'leverage':'1','automargin':'0'}}, 'quote_binding':quote}
        key=_local_strategy_position_key_ref(order.data._name,order.tradeid)
        binding={'schema':'bt_api.strategy-position-binding.v1','local_position_key_ref':key}
        prepared=flow.prepare_submit(intent_id='intent1',submit_payload=payload,recovery_binding=binding,strategy_position_owner_payload=_strategy_position_owner_payload('feed1',7,key),intent_context=context)
        manifest=flow.manifest('intent1')
        issued=dict(prepared.recovery_binding)
        assert dict(manifest['recovery_binding'])==issued
        fill={'commission_currency':'USD','match_time_ns':11,'quote_source_ref':'quote1','quote_generation':'generation1','quote_cursor':2,'quote_instrument':'X'}
        event_context={'data_name':'feed1','instrument':'X','bar_index':1,'datetime_hex':(1.).hex(),'comminfo':context['comminfo'],'commission_currency':'USD','quote_source_ref':'quote1','quote_generation':'generation1','quote_cursor':2,'quote_instrument':'X','quote_as_of_ns':10}
        # Same real event-context port and fact vector; positive legacy control
        # differs only in binding representation. Not a real provider event.
        legacy=dict(manifest,recovery_binding={'data_name':'feed1','tradeid':7})
        assert _validate_recovery_event_context(event_context,legacy,context,fill)==event_context
        for name, raw, wrong_manifest in (
            ('wrong_quote_generation', dict(event_context, quote_generation='changed'), legacy),
            ('wrong_feed_owner', event_context, dict(legacy, recovery_binding={'data_name':'feed2','tradeid':7})),
        ):
            try:
                _validate_recovery_event_context(raw, wrong_manifest, context, fill)
            except ServiceExecutionRecoveryError as error:
                assert error.code == 'RECOVERY_EVENT_CONTEXT_MISMATCH', (name, error.code)
            else:
                raise AssertionError(name + ' was accepted')
        try:
            _validate_recovery_event_context(event_context,manifest,context,fill)
        except ServiceExecutionRecoveryError as error:
            assert error.code=='RECOVERY_EVENT_CONTEXT_MISMATCH', error.code
            outcome=error.code
        else:
            raise AssertionError('expected committed new-schema attestation mismatch')
        print(json.dumps({'real_sdk_flow':'V2','real_execution_sqlite':'temporary','real_bt_strategy':type(strategy).__name__,'real_bt_order':type(order).__name__,'real_bt_attestor':type(attestor).__name__,'persisted_binding_schema':issued['schema'],'legacy_binding_control':'PASS','wrong_feed_owner_control':'REJECTED','wrong_quote_generation_control':'REJECTED','sdk_issued_binding':outcome,'candidate_status':'V2_CALLBACK_REPLAY_BLOCKED'},sort_keys=True))
        flow.release_consumer_lease('owner-token')
    finally:
        facade.close()
