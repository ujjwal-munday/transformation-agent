"""Common biller names for the same thing. Suggestions only: always shown for checking.

Each list runs from the most to the least specific name, and the most specific
field present is the one suggested.
"""
import re
from app.transformations.structure import local_name

TERMS = {
    'our reference': 'transactionid txnid transactionreference transactionref txnreference txnref transactionnumber requestid requestreference paymentreference paymentid externaltransactionid externalid externalreference clientreference clienttransactionid merchantreference originalreference messageid traceid referencenumber referenceid reference ref',
    'account': 'accountnumber accountno acctnumber acctno accountid accountreference customeraccount customeraccountnumber meternumber meterno customernumber customerno customerreference customerref consumernumber subscriberid subscribernumber smartcardnumber smartcard decodernumber contractnumber policynumber studentid studentnumber registrationnumber billnumber billreference invoicenumber controlnumber customerid customercode',
    'phone': 'msisdn mobilenumber mobileno mobile phonenumber phoneno phone customermsisdn payermsisdn customerphone payerphone payermobile contactnumber telephone',
    'amount': 'amount paymentamount paidamount amountpaid transactionamount txnamount totalamount amt',
    'amount due': 'amountdue dueamount outstandingbalance outstandingamount billamount totaldue balancedue invoiceamount outstanding balance',
    'currency': 'currency currencycode paymentcurrency curr ccy',
    'customer name': 'customername accountname accountholdername subscribername consumername fullname payername beneficiaryname name',
    'result code': 'responsecode resultcode statuscode respcode returncode code',
    'result text': 'responsemessage resultmessage statusmessage responsedescription resultdescription statusdescription resultdesc responsedesc message description',
    'partner reference': 'partnerreference providerreference billerreference receiptnumber receiptno receiptid receipt confirmationnumber confirmationcode billertransactionid partnertransactionid vendorreference',
    'token': 'token electricitytoken rechargetoken tokennumber vouchercode voucher pin',
    'channel': 'channel sourcechannel paymentchannel channelcode channelid channelname',
    'payment status': 'paymentstatus transactionstatus txnstatus',
}
ORDER = {name: (concept, rank) for concept, names in TERMS.items() for rank, name in enumerate(names.split())}
REASON = 'Common billing term for the same thing'


def concept(path):
    parts = [re.sub(r'[^a-z0-9]', '', local_name(p).lower()) for p in path if not isinstance(p, int)]
    if not parts:
        return None
    if len(parts) > 1:
        # payer.name and customer.number only make sense with their parent.
        joined = ORDER.get(parts[-2] + parts[-1])
        if joined:
            return joined
    if parts[-1] in ('name', 'number', 'id') and len(parts) > 1:
        return None
    return ORDER.get(parts[-1])


def suggest(target, candidates):
    wanted = concept(target)
    if not wanted:
        return None
    found = sorted((match[1], name) for name, path in candidates.items() if (match := concept(path)) and match[0] == wanted[0])
    if not found or (len(found) > 1 and found[0][0] == found[1][0]):
        return None
    return found[0][1]
