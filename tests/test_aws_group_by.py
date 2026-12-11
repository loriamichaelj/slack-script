import unittest
from datetime import timedelta

from helpers import NOW, make_spec

from anomaly_alerts.providers.aws import AwsProvider


class Pager:
    def __init__(self, pages):
        self.pages, self.kwargs = pages, None

    def paginate(self, **kwargs):
        self.kwargs = kwargs
        return self.pages


class FakeCloudWatch:
    def __init__(self, metrics, values):
        self.list = Pager([{"Metrics": metrics}])
        self.values = values
        self.data = None

    def get_paginator(self, name):
        if name == "list_metrics":
            return self.list
        fake = self

        class Data:
            def paginate(self, **kwargs):
                fake.data = kwargs
                return [
                    {
                        "MetricDataResults": [
                            {
                                "Id": q["Id"],
                                "Timestamps": [
                                    NOW - timedelta(minutes=10),
                                    NOW - timedelta(minutes=15),
                                ],
                                "Values": fake.values[
                                    q["MetricStat"]["Metric"]["Dimensions"][0]["Value"]
                                ],
                            }
                            for q in kwargs["MetricDataQueries"]
                        ]
                    }
                ]

        return Data()


def fn(name, **extra):
    return {
        "Dimensions": [{"Name": "FunctionName", "Value": name}]
        + [{"Name": k, "Value": v} for k, v in extra.items()]
    }


class AwsGroupByTests(unittest.TestCase):
    def spec(self, **selector):
        base = {
            "region": "us-east-1",
            "namespace": "AWS/Lambda",
            "metric": "Errors",
            "stat": "Sum",
            "group_by": ["FunctionName"],
        }
        base.update(selector)
        return make_spec(selector=base)

    def test_one_series_per_function_found(self):
        cw = FakeCloudWatch(
            [fn("app"), fn("new-fn"), fn("app", Resource="app:live")],
            {"app": [1, 2], "new-fn": [0, 0]},
        )
        series = AwsProvider(client_factory=lambda r: cw).fetch(
            self.spec(), NOW - timedelta(hours=6), NOW
        )
        self.assertEqual(cw.list.kwargs["Dimensions"], [{"Name": "FunctionName"}])
        self.assertEqual(
            [s.group for s in series], ["app", "new-fn"]
        )  # the alias split is left out
        self.assertEqual([p.value for p in series[0].points], [2.0, 1.0])  # oldest first
        self.assertEqual(len(cw.data["MetricDataQueries"]), 2)

    def test_nothing_found_is_one_empty_series(self):
        cw = FakeCloudWatch([], {})
        series = AwsProvider(client_factory=lambda r: cw).fetch(self.spec(), NOW, NOW)
        self.assertEqual((len(series), series[0].points, series[0].group), (1, [], None))
