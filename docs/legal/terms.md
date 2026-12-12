# LexicRo — Terms of Service


**Last updated:** 2026-12-12

These terms govern your use of the LexicRo API at `api.lexicro.com`, the demo at
`demo.lexicro.com`, and the website at `lexicro.com` (together, **the Service**). By requesting
an API key, sending a request, or buying a subscription, you accept them.

## 1. Who we are

The Service is operated by **Abolins Peter Andrew Persoană Fizică Autorizată** (**we**, **us**),
a Romanian sole trader:

- Registered office: Strada Bratislava, Nr. 18, Ap. B10, Municipiul Constanța, Județul Constanța,
  Romania
- Fiscal code (CUI): 49246963
- Trade Register number: F2023001194136 · EUID: ROONRC.F2023001194136
- Email: contact@lexicro.com

## 2. What the Service is

LexicRo analyses Romanian text and returns linguistic information: lemmas, part-of-speech tags,
morphological features and verb conjugations, as JSON. What each endpoint does is documented at
<https://api.lexicro.com/guide>.

**What you pay for is access to the Service:** a daily request allowance, its availability, and
support. A subscription does not buy, and no plan restricts, any right in the linguistic content
the Service returns (§5).

## 3. Plans and allowances

| Plan | Price | Daily allowance |
|---|---|---|
| Anonymous (no key) | free | 10 requests per IP address |
| Free (API key) | free | 1,000 requests |
| Starter | €9 per month + VAT | 10,000 requests |

Starter is coming soon. Until then, write to contact@lexicro.com if you need more than the Free plan.

Larger volumes: write to contact@lexicro.com.

- A **day** is a calendar day in UTC. Allowances reset at 00:00 UTC, and unused requests do not
  carry over.
- A request **counts** when it is accepted with a valid key, or from your IP address without
  one, including requests the Service rejects as invalid input. Requests refused because the
  allowance is used up do not count, and a request that fails because of an error on our side
  (an HTTP 5xx response) is given back to your allowance.
- Past the allowance, the Service answers **HTTP 429** until the next day. There are no overage
  charges.
- We may change the allowances of the free plans at any time. We change a paid plan's allowance
  or price only as described in §11.

## 4. API keys and accounts

- Free keys are issued to a verified email address. Keep your key secret. Anyone who has it can
  use your allowance.
- One free key per person or organisation, unless we agree otherwise. Don't obtain several free
  keys, or rotate IP addresses, to get round an allowance.
- We store only a hash of each key and cannot show it to you again. If a key is lost or leaked,
  ask us to revoke it and issue a new one.

## 5. The output and its licence

The Service's results are derived in part from resources licensed under the **Creative Commons
Attribution-ShareAlike 4.0** licence (CC BY-SA 4.0). We therefore provide the **output under
CC BY-SA 4.0** too. The required attribution is at <https://api.lexicro.com/attribution>.

**These terms place no restriction on what you do with output you have received.** You may use,
adapt and share it, commercially or not, under CC BY-SA 4.0 and its attribution and ShareAlike
conditions. Nothing in these terms, and no plan, adds to those conditions or takes away from
them.

The rest of these terms govern access to the Service, not the output.

## 6. Acceptable use

When using the Service, don't:

- get round, or try to get round, allowances, rate limits or key checks;
- resell or sublicense **access to the Service itself** (for example, by proxying it as an API
  of your own, or sharing a key between unrelated users). Building products that use the output
  is fine (§5);
- send traffic intended to degrade the Service for others, or probe it for vulnerabilities
  without our written agreement;
- send content whose processing would be unlawful.

We may suspend or revoke a key that breaks these rules. Where it is practical, we write to you
first.

## 7. Your text

Text you send is processed to produce the response, and **the Service does not store it**. What
we do record (IP addresses, timestamps, endpoints and usage counts) is described in the
[Privacy Policy](/privacy). The Service is not designed for special categories of
personal data, so avoid sending text containing them.

## 8. No warranty of accuracy

Linguistic analysis is statistical and can be wrong. Published accuracy figures describe
performance on a stated test set, not a promise about any particular text. Check the output
before relying on it for anything that matters.

## 9. Availability

We run the Service on a **best-effort basis, with no service-level agreement**. Maintenance,
updates and faults may interrupt it, and endpoints may change. Breaking changes are announced in
the documentation in advance where possible.

## 10. Subscriptions, payment and cancellation

- Paid plans are sold through a **payment provider acting as merchant of record**. The provider
  sells you the subscription, takes payment, and charges and remits VAT or sales tax. It is named
  at checkout and on your receipt, and its buyer terms apply to the purchase as well as these
  terms.
- Subscriptions renew monthly until cancelled. You can cancel at any time. The plan then stays
  active until the end of the period you have paid for, and is not renewed.
- Refunds and the EU right of withdrawal: see the [Refund Policy](/refunds).
- If a payment fails or a subscription ends, the key returns to the Free plan. It is not
  deleted.

## 11. Changes to these terms and to paid plans

We may update these terms; the date at the top shows the current version. For a **material
change** that affects paid subscribers, including any price increase, we email subscribers at
least **30 days** before it takes effect. If you don't accept the change, cancel before then.

## 12. Suspension and termination

You can stop using the Service and ask us to delete your key and email address at any time. We
may suspend or end your access for a serious or repeated breach of these terms, or if we stop
offering the Service. If we stop offering a paid plan, we refund the unused part of the current
period.

## 13. Liability

- To the extent the law allows, our total liability to you for any claim about the Service is
  limited to **the fees you paid us in the 12 months before the claim**, or €0 on a free plan.
- We are not liable for indirect or consequential loss, such as lost profit or lost data.
- None of this limits liability that cannot be limited by law, including for intent or gross
  negligence, for death or personal injury, or under mandatory consumer-protection rules.

## 14. Law and disputes

These terms are governed by Romanian law. Disputes go to the competent courts of Constanța,
Romania. If you are a consumer, you also keep the protection of the mandatory law of your
country of residence, and the right to bring proceedings there.


## 15. Contact

contact@lexicro.com
