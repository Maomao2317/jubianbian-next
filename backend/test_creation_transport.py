import io,json,unittest
from contextlib import nullcontext
from unittest.mock import patch
from app import creation_transport as transport, providers
from app.errors import ArkAcceptedResponseError

class CreationTransportTests(unittest.TestCase):
    def event(self,kind,status):
        return ('data: '+json.dumps({'type':kind,'response':{'id':'synthetic','status':status}})+'\n').encode()
    def test_creation_honors_no_store_and_keeps_video_transport_unchanged(self):
        original=providers._ark_stream_response
        with patch.object(providers,'ark_urlopen',return_value=io.BytesIO(self.event('response.completed','completed'))) as call:
            result=transport._ark_stream_response({'model':'text','store':False},'synthetic')
        payload=json.loads(call.call_args.args[0].data)
        self.assertFalse(payload['store']); self.assertTrue(payload['stream'])
        self.assertEqual(call.call_args.args[0].get_header('Content-type'),'application/json')
        self.assertEqual(result['status'],'completed')
        self.assertIs(providers._ark_stream_response,original)
    def test_unstored_accepted_request_is_never_polled(self):
        with patch.object(providers,'ark_urlopen',return_value=io.BytesIO(self.event('response.created','in_progress'))), patch.object(providers,'_ark_poll_response') as poll:
            with self.assertRaises(ArkAcceptedResponseError): transport._ark_stream_response({'store':False},'synthetic')
        poll.assert_not_called()
    def test_malformed_sse_is_ignored(self):
        with patch.object(providers,'ark_urlopen',return_value=io.BytesIO(b'data: {broken}\n'+self.event('response.completed','completed'))):
            self.assertEqual(transport._ark_stream_response({'store':False},'synthetic')['status'],'completed')
    def test_creation_shares_admission_and_strips_private_field(self):
        with patch.object(transport,'_ark_stream_response',return_value={'usage':{}}) as call, patch.object(providers,'_ark_generation_semaphore',nullcontext()), patch.object(providers,'_ark_key_generation_semaphore',return_value=nullcontext()), patch.object(providers,'capacity',return_value=nullcontext()), patch.object(providers.provider_budget,'reserve',return_value='reservation') as reserve, patch.object(providers.provider_budget,'finish') as finish:
            transport.ark_stream_response({'model':'text','_jbb_token_reservation':123},'synthetic')
        self.assertNotIn('_jbb_token_reservation',call.call_args.args[0]); self.assertEqual(reserve.call_args.kwargs['tokens'],123); finish.assert_called_once()

if __name__=='__main__': unittest.main()
